#!/usr/bin/env node
/*
 * Market Vision Railway relay — live exact-CME ticks for the dashboard.
 *
 * Holds the tastytrade read-only OAuth grant server-side (env vars only,
 * never printed), maintains ONE DXLink websocket for ES/NQ front-contract
 * Quote/Trade/Summary + 1m candles, and pushes coalesced tick updates and
 * 1m candle closes to dashboard browsers over its own websocket.
 *
 * Analysis/display only. No order or account endpoints are touched.
 * If tastytrade auth or the feed fails, the relay stays up, reports
 * feed:"down" on /health and to clients, and the dashboard keeps its
 * GitHub seed + exact_cme.json polling path untouched.
 *
 * Env:
 *   PORT                        Railway sets this.
 *   TASTYTRADE_CLIENT_ID        \
 *   TASTYTRADE_CLIENT_SECRET     > set by Fresh in Railway Variables.
 *   TASTYTRADE_REFRESH_TOKEN    /
 *   MV_RELAY_MOCK=1             synthetic feed for local testing only.
 *   MV_RELAY_TOKEN              optional shared token (?token= on /ws).
 *   MV_ALLOWED_ORIGINS          comma list; default GitHub Pages + local.
 */
'use strict';
const http = require('http');
const { WebSocketServer } = require('ws');

const PORT = process.env.PORT || 8080;
const MOCK = process.env.MV_RELAY_MOCK === '1';
const RELAY_TOKEN = process.env.MV_RELAY_TOKEN || '';
const ALLOWED_ORIGINS = (process.env.MV_ALLOWED_ORIGINS ||
  'https://fresh90211.github.io,http://localhost,http://127.0.0.1')
  .split(',').map(s => s.trim()).filter(Boolean);
const PRODUCTS = ['ES', 'NQ'];
const TICK_COALESCE_MS = 100;      // max 10 pushes/sec/client
const STALE_MS = 30000;            // no DXLink event this long => stale label
const BASE = 'https://api.tastyworks.com';
const EVENT_FIELDS = {
  Quote: ['eventType', 'eventSymbol', 'bidTime', 'bidPrice', 'bidSize',
          'askTime', 'askPrice', 'askSize'],
  Trade: ['eventType', 'eventSymbol', 'time', 'price', 'size', 'dayVolume'],
  Summary: ['eventType', 'eventSymbol', 'openInterest', 'dayOpenPrice',
            'dayHighPrice', 'dayLowPrice', 'prevDayClosePrice'],
  Candle: ['eventType', 'eventSymbol', 'eventTime', 'eventFlags', 'index',
           'time', 'sequence', 'count', 'open', 'high', 'low', 'close',
           'volume', 'vwap', 'bidVolume', 'askVolume', 'openInterest'],
};

const log = (...a) => console.log(new Date().toISOString(), ...a);
const num = v => { const f = parseFloat(v); return Number.isFinite(f) ? f : null; };
const sanitize = s => String(s || '').replace(/\s+/g, ' ').slice(0, 300);

/* ---------------- state (mirrors exact_cme.json instrument shape) ------- */
const feed = {
  status: MOCK ? 'mock' : 'starting',   // starting|up|stale|down|mock
  detail: MOCK ? 'synthetic mock feed (MV_RELAY_MOCK=1)' : 'connecting',
  connectedAtMs: null, lastEventAtMs: null, reconnects: 0,
};
const instruments = {};
for (const p of PRODUCTS) {
  instruments[p] = {
    contract: null, streamerSymbol: null, expiration: null,
    bid: null, bidSize: null, ask: null, askSize: null,
    last: null, lastSize: null, dayVolume: null, tradeTimeMs: null,
    receivedAtMs: null, dayOpen: null, dayHigh: null, dayLow: null,
    prevClose: null, openInterest: null,
    candles1m: [], candleCount: 0, source: 'railway-relay',
  };
}
const candleMaps = { ES: new Map(), NQ: new Map() };  // timeMs -> bar array
const symbolToProduct = {};                            // streamer -> ES/NQ

function snapshot() {
  return {
    type: 'snapshot', asOfMs: Date.now(),
    source: 'tastytrade DXLink (dxFeed) exact CME front contract via Railway relay',
    provenance: 'Exact CME print via personal tastytrade read-only grant; ' +
      'display/headline only, no signal vote. Public redistribution ' +
      'rights not confirmed.',
    feed: { ...feed, ageMs: feed.lastEventAtMs ? Date.now() - feed.lastEventAtMs : null },
    instruments,
  };
}

/* ---------------- client broadcast -------------------------------------- */
const clients = new Set();
let dirty = new Set(), flushTimer = null;
function broadcast(obj) {
  const msg = JSON.stringify(obj);
  for (const ws of clients) if (ws.readyState === 1) ws.send(msg);
}
function markDirty(product) {
  dirty.add(product);
  if (!flushTimer) flushTimer = setTimeout(() => {
    flushTimer = null;
    const updates = {};
    for (const p of dirty) {
      const i = instruments[p];
      updates[p] = { contract: i.contract, bid: i.bid, bidSize: i.bidSize,
        ask: i.ask, askSize: i.askSize, last: i.last, lastSize: i.lastSize,
        dayVolume: i.dayVolume, tradeTimeMs: i.tradeTimeMs,
        receivedAtMs: i.receivedAtMs, dayOpen: i.dayOpen,
        dayHigh: i.dayHigh, dayLow: i.dayLow, prevClose: i.prevClose,
        openInterest: i.openInterest };
    }
    dirty = new Set();
    broadcast({ type: 'tick', asOfMs: Date.now(), feed: feed.status, updates });
  }, TICK_COALESCE_MS);
}
function setFeed(status, detail) {
  if (feed.status !== status || feed.detail !== detail) {
    feed.status = status; feed.detail = detail;
    log('feed', status, '-', detail);
    broadcast({ type: 'status', asOfMs: Date.now(),
      feed: { ...feed, ageMs: feed.lastEventAtMs ? Date.now() - feed.lastEventAtMs : null } });
  }
}

/* ---------------- candle handling --------------------------------------- */
function onCandle(product, ev) {
  const t = num(ev.time), o = num(ev.open), h = num(ev.high),
        l = num(ev.low), c = num(ev.close);
  if (t == null || o == null || h == null || l == null || c == null || c <= 0) return;
  const bar = [Math.trunc(t), o, h, l, c, num(ev.volume) || 0, num(ev.vwap)];
  const map = candleMaps[product];
  const isNewMinute = !map.has(bar[0]) &&
    [...map.keys()].every(k => k < bar[0]);
  if (isNewMinute && map.size) {
    const prevT = Math.max(...map.keys());
    broadcast({ type: 'candleClose', asOfMs: Date.now(), symbol: product,
                candle: map.get(prevT) });
  }
  map.set(bar[0], bar);
  // keep ~2 sessions of 1m bars, oldest first
  if (map.size > 3000) for (const k of [...map.keys()].sort((a, b) => a - b)
      .slice(0, map.size - 3000)) map.delete(k);
  const inst = instruments[product];
  inst.candles1m = [...map.values()].sort((a, b) => a[0] - b[0]).slice(-420);
  inst.candleCount = map.size;
}

/* ---------------- tastytrade REST (read-only) ---------------------------- */
async function rest(method, path, accessToken, payload, params) {
  let url = BASE + path;
  if (params) url += '?' + new URLSearchParams(params).toString();
  const headers = { 'User-Agent': 'market-vision-relay/1.0',
                    Accept: 'application/json' };
  if (accessToken) headers.Authorization = 'Bearer ' + accessToken;
  let body;
  if (payload) { headers['Content-Type'] = 'application/json';
                 body = JSON.stringify(payload); }
  const resp = await fetch(url, { method, headers, body,
                                  signal: AbortSignal.timeout(30000) });
  const text = await resp.text();
  if (!resp.ok) {
    let detail = '';
    try { const j = JSON.parse(text);
          detail = sanitize((j.error && (j.error.code + ' ' + j.error.message)) ||
                            j.error_description || ''); } catch {}
    throw new Error(`${method} ${path} -> HTTP ${resp.status}` +
                    (detail ? ': ' + detail : ''));
  }
  try { return JSON.parse(text); }
  catch { throw new Error(`${method} ${path} -> non-JSON response`); }
}

async function mintAccessToken() {
  const missing = ['TASTYTRADE_CLIENT_ID', 'TASTYTRADE_CLIENT_SECRET',
                   'TASTYTRADE_REFRESH_TOKEN'].filter(n => !process.env[n]);
  if (missing.length) throw new Error('missing env secrets: ' + missing.join(', '));
  const resp = await rest('POST', '/oauth/token', null, {
    grant_type: 'refresh_token',
    refresh_token: process.env.TASTYTRADE_REFRESH_TOKEN,
    client_secret: process.env.TASTYTRADE_CLIENT_SECRET,
    client_id: process.env.TASTYTRADE_CLIENT_ID,
  });
  if (!resp.access_token) throw new Error('POST /oauth/token -> no access_token');
  return resp.access_token;
}

async function resolveContracts(accessToken) {
  const params = [['only-active-futures', 'true'],
                  ['product-code[]', 'ES'], ['product-code[]', 'NQ']];
  const resp = await rest('GET', '/instruments/futures', accessToken, null, params);
  const items = (resp.data && resp.data.items) || [];
  const chosen = {};
  for (const p of PRODUCTS) {
    const rows = items.filter(r => r['product-code'] === p);
    if (!rows.length) throw new Error('no active futures returned for ' + p);
    const pool = rows.filter(r => r['active-month'] === true);
    const pick = (pool.length ? pool : rows)
      .sort((a, b) => String(a['expiration-date'] || '9999')
        .localeCompare(String(b['expiration-date'] || '9999')))[0];
    if (!pick['streamer-symbol']) throw new Error(p + ' contract has no streamer-symbol');
    chosen[p] = pick;
  }
  return chosen;
}

async function quoteToken(accessToken) {
  const resp = await rest('GET', '/api-quote-tokens', accessToken);
  const d = resp.data || {};
  if (!d.token || !d['dxlink-url'])
    throw new Error('GET /api-quote-tokens -> missing token or dxlink-url');
  return { token: d.token, url: d['dxlink-url'] };
}

/* Candle backfill start: prior trading day 9:25 AM ET (same as collector). */
function historyFromMs() {
  const now = new Date();
  const et = new Date(now.toLocaleString('en-US', { timeZone: 'America/New_York' }));
  et.setDate(et.getDate() - 1); et.setHours(9, 25, 0, 0);
  // convert ET wall time back to epoch via the offset at that moment
  const asUtc = Date.UTC(et.getFullYear(), et.getMonth(), et.getDate(), 9, 25);
  const etAtUtc = new Date(new Date(asUtc)
    .toLocaleString('en-US', { timeZone: 'America/New_York' }));
  return asUtc + (asUtc - etAtUtc.getTime());
}

/* ---------------- DXLink feed ------------------------------------------- */
function parseFeedData(frame, fieldsMap) {
  const data = frame.data || [];
  if (!data.length) return;
  const label = data[0], fields = fieldsMap[label];
  if (!fields) return;
  const restItems = data.slice(1);
  let rows;
  if (restItems.length && restItems.every(r => Array.isArray(r))) rows = restItems;
  else {
    rows = [];
    for (let i = 0; i + fields.length <= restItems.length; i += fields.length)
      rows.push(restItems.slice(i, i + fields.length));
  }
  const receivedMs = Date.now();
  for (const row of rows) {
    const ev = {};
    fields.forEach((f, i) => { ev[f] = row[i]; });
    const sym = ev.eventSymbol;
    if (!sym) continue;
    const product = symbolToProduct[sym] ||
      symbolToProduct[String(sym).replace(/\{.*\}$/, '')];
    if (!product) continue;
    feed.lastEventAtMs = receivedMs;
    const inst = instruments[product];
    if (label === 'Quote') {
      inst.bid = num(ev.bidPrice); inst.bidSize = num(ev.bidSize);
      inst.ask = num(ev.askPrice); inst.askSize = num(ev.askSize);
      inst.receivedAtMs = receivedMs; markDirty(product);
    } else if (label === 'Trade') {
      inst.last = num(ev.price); inst.lastSize = num(ev.size);
      inst.dayVolume = num(ev.dayVolume);
      inst.tradeTimeMs = num(ev.time) ? Math.trunc(num(ev.time)) : null;
      inst.receivedAtMs = receivedMs; markDirty(product);
    } else if (label === 'Summary') {
      inst.dayOpen = num(ev.dayOpenPrice); inst.dayHigh = num(ev.dayHighPrice);
      inst.dayLow = num(ev.dayLowPrice); inst.prevClose = num(ev.prevDayClosePrice);
      inst.openInterest = num(ev.openInterest);
      inst.receivedAtMs = receivedMs; markDirty(product);
    } else if (label === 'Candle') {
      onCandle(product, ev);
    }
  }
}

function connectDxLink(url, token, contracts) {
  return new Promise((resolve, reject) => {
    const fieldsMap = JSON.parse(JSON.stringify(EVENT_FIELDS));
    const channel = 3;
    let authorized = false, settled = false;
    const ws = new WebSocket(url);   // Node >= 22 built-in client
    const handshakeTimer = setTimeout(() => {
      if (!settled) { settled = true; try { ws.close(); } catch {}
        reject(new Error('DXLink handshake timed out (authorized=' + authorized + ')')); }
    }, 20000);
    const send = frame => ws.send(JSON.stringify(frame));
    ws.onopen = () => send({ type: 'SETUP', channel: 0,
      version: '0.1-DXF-JS/0.3.0', keepaliveTimeout: 60,
      acceptKeepaliveTimeout: 60 });
    ws.onmessage = msg => {
      let frame;
      try { frame = JSON.parse(msg.data); } catch { return; }
      const t = frame.type;
      if (t === 'AUTH_STATE' && frame.state === 'UNAUTHORIZED' && !authorized) {
        send({ type: 'AUTH', channel: 0, token });
      } else if (t === 'AUTH_STATE' && frame.state === 'AUTHORIZED') {
        authorized = true;
        send({ type: 'CHANNEL_REQUEST', channel, service: 'FEED',
               parameters: { contract: 'AUTO' } });
      } else if (t === 'CHANNEL_OPENED' && frame.channel === channel) {
        send({ type: 'FEED_SETUP', channel, acceptAggregationPeriod: 0.1,
               acceptDataFormat: 'COMPACT', acceptEventFields: EVENT_FIELDS });
      } else if (t === 'FEED_CONFIG' && frame.channel === channel) {
        const negotiated = frame.eventFields || {};
        for (const [label, fields] of Object.entries(negotiated))
          if (Array.isArray(fields) && fields.length) fieldsMap[label] = fields;
        const add = [];
        for (const p of PRODUCTS) {
          const sym = contracts[p]['streamer-symbol'];
          for (const etype of ['Quote', 'Trade', 'Summary'])
            add.push({ type: etype, symbol: sym });
          add.push({ type: 'Candle', symbol: sym + '{=1m}',
                     fromTime: historyFromMs() });
        }
        send({ type: 'FEED_SUBSCRIPTION', channel, reset: true, add });
        clearTimeout(handshakeTimer);
        if (!settled) { settled = true; resolve(ws); }
      } else if (t === 'FEED_DATA') {
        parseFeedData(frame, fieldsMap);
      } else if (t === 'KEEPALIVE') {
        send({ type: 'KEEPALIVE', channel: 0 });
      } else if (t === 'ERROR') {
        const err = new Error('DXLink ERROR: ' +
          sanitize((frame.error || '') + ' ' + (frame.message || '')));
        if (!settled) { settled = true; clearTimeout(handshakeTimer); reject(err); }
        else { log(err.message); try { ws.close(); } catch {} }
      }
    };
    ws.onerror = () => { /* onclose follows; handled there */ };
    ws.onclose = ev => {
      clearTimeout(handshakeTimer);
      if (!settled) { settled = true;
        reject(new Error('DXLink closed during handshake (code ' + ev.code + ')')); }
      else if (feed._ws === ws) feed._ws = null, scheduleReconnect(
        'DXLink closed (code ' + ev.code + ')');
    };
  });
}

let reconnectTimer = null, backoffMs = 1000;
function scheduleReconnect(reason) {
  if (MOCK || reconnectTimer) return;
  setFeed('down', reason + ' — reconnecting; dashboard seed path stands');
  feed.reconnects++;
  const wait = Math.min(60000, backoffMs) + Math.random() * 1000;
  backoffMs = Math.min(60000, backoffMs * 2);
  log('reconnect in', Math.round(wait / 1000) + 's');
  reconnectTimer = setTimeout(() => { reconnectTimer = null; startFeed(); }, wait);
}

async function startFeed() {
  if (MOCK) return startMock();
  try {
    setFeed('starting', 'authenticating tastytrade (read-only)');
    const accessToken = await mintAccessToken();
    const contracts = await resolveContracts(accessToken);
    for (const p of PRODUCTS) {
      instruments[p].contract = contracts[p].symbol;
      instruments[p].streamerSymbol = contracts[p]['streamer-symbol'];
      instruments[p].expiration = contracts[p]['expiration-date'];
      symbolToProduct[contracts[p]['streamer-symbol']] = p;
    }
    const { token, url } = await quoteToken(accessToken);
    const ws = await connectDxLink(url, token, contracts);
    feed._ws = ws;
    feed.connectedAtMs = Date.now();
    backoffMs = 1000;
    setFeed('up', 'DXLink live: ' +
      PRODUCTS.map(p => p + ' ' + instruments[p].contract).join(', '));
    broadcast(snapshot());
  } catch (err) {
    scheduleReconnect(sanitize(err.message));
  }
}

/* ---------------- mock feed (local test only) ---------------------------- */
function startMock() {
  const px = { ES: 7400.25, NQ: 27880 };
  for (const p of PRODUCTS) {
    instruments[p].contract = p === 'ES' ? '/ESH7' : '/NQH7';
    instruments[p].streamerSymbol = p === 'ES' ? '/ESH27:XCME' : '/NQH27:XCME';
    instruments[p].prevClose = px[p] - 12;
  }
  setFeed('mock', 'synthetic mock feed (MV_RELAY_MOCK=1) — NOT real prices');
  const minute = () => Math.floor(Date.now() / 60000) * 60000;
  let curMinute = minute();
  const bars = {};
  setInterval(() => {
    const now = Date.now();
    for (const p of PRODUCTS) {
      const step = p === 'ES' ? 0.25 : 1;
      px[p] += (Math.random() - 0.48) * step * 2;
      px[p] = Math.round(px[p] / step) * step;
      const i = instruments[p];
      i.last = px[p]; i.lastSize = 1 + Math.floor(Math.random() * 9);
      i.bid = px[p] - step; i.ask = px[p] + step;
      i.bidSize = 10; i.askSize = 12;
      i.dayVolume = (i.dayVolume || 100000) + i.lastSize;
      i.tradeTimeMs = now; i.receivedAtMs = now;
      feed.lastEventAtMs = now;
      const m = minute();
      if (!bars[p] || bars[p][0] !== m) {
        if (bars[p]) broadcast({ type: 'candleClose', asOfMs: now,
                                 symbol: p, candle: bars[p] });
        bars[p] = [m, px[p], px[p], px[p], px[p], 0, px[p]];
        candleMaps[p].set(m, bars[p]);
      }
      const b = bars[p];
      b[2] = Math.max(b[2], px[p]); b[3] = Math.min(b[3], px[p]);
      b[4] = px[p]; b[5] += i.lastSize;
      i.candles1m = [...candleMaps[p].values()].slice(-420);
      i.candleCount = candleMaps[p].size;
      markDirty(p);
    }
    curMinute = minute();
  }, 500);
}

/* stale watchdog: label, never fake freshness */
setInterval(() => {
  if (MOCK || feed.status === 'down' || feed.status === 'starting') return;
  const age = feed.lastEventAtMs ? Date.now() - feed.lastEventAtMs : Infinity;
  if (age > STALE_MS && feed.status === 'up')
    setFeed('stale', 'no DXLink event for ' + Math.round(age / 1000) +
      's (market closed or feed quiet) — age shown honestly');
  else if (age <= STALE_MS && feed.status === 'stale')
    setFeed('up', 'DXLink events flowing again');
}, 5000);

/* ---------------- HTTP + websocket server -------------------------------- */
function originAllowed(origin) {
  if (!origin) return true;               // non-browser clients (health)
  return ALLOWED_ORIGINS.some(o => origin === o || origin.startsWith(o + ':'));
}
const server = http.createServer((req, res) => {
  const origin = req.headers.origin;
  const cors = originAllowed(origin) && origin
    ? { 'Access-Control-Allow-Origin': origin, Vary: 'Origin' } : {};
  if (req.method === 'OPTIONS') {
    res.writeHead(204, { ...cors, 'Access-Control-Allow-Methods': 'GET',
                         'Access-Control-Allow-Headers': 'Content-Type' });
    return res.end();
  }
  const path = (req.url || '/').split('?')[0];
  if (path === '/health') {
    res.writeHead(200, { 'Content-Type': 'application/json', ...cors });
    return res.end(JSON.stringify({
      ok: true, service: 'market-vision-railway-relay',
      feed: feed.status, feedDetail: feed.detail,
      lastEventAgeMs: feed.lastEventAtMs ? Date.now() - feed.lastEventAtMs : null,
      clients: clients.size, reconnects: feed.reconnects,
      contracts: { ES: instruments.ES.contract, NQ: instruments.NQ.contract },
      note: feed.status === 'up' || feed.status === 'mock'
        ? 'live ticks flowing' :
        'feed down/stale — dashboard keeps GitHub seed + exact_cme.json polling',
    }));
  }
  if (path === '/snapshot') {
    res.writeHead(200, { 'Content-Type': 'application/json', ...cors });
    return res.end(JSON.stringify(snapshot()));
  }
  res.writeHead(200, { 'Content-Type': 'text/plain', ...cors });
  res.end('Market Vision relay. GET /health, GET /snapshot, WS /ws\n');
});

const wss = new WebSocketServer({ noServer: true });
server.on('upgrade', (req, socket, head) => {
  const url = new URL(req.url, 'http://localhost');
  if (url.pathname !== '/ws') return socket.destroy();
  if (!originAllowed(req.headers.origin)) {
    log('rejected ws origin', sanitize(req.headers.origin));
    return socket.destroy();
  }
  if (RELAY_TOKEN && url.searchParams.get('token') !== RELAY_TOKEN)
    return socket.destroy();
  wss.handleUpgrade(req, socket, head, ws => {
    clients.add(ws);
    ws.send(JSON.stringify(snapshot()));
    ws.on('close', () => clients.delete(ws));
    ws.on('error', () => clients.delete(ws));
  });
});
/* drop dead clients */
setInterval(() => {
  for (const ws of clients) {
    if (ws.readyState !== 1) { clients.delete(ws); continue; }
    try { ws.ping(); } catch { clients.delete(ws); }
  }
}, 30000);

server.listen(PORT, () => {
  log('relay listening on :' + PORT, MOCK ? '(MOCK feed)' : '');
  startFeed();
});
