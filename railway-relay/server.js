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
 * Also builds a per-level footprint + shadow absorption flags from
 * classified Trade prints (see footprint block below; no vote).
 * BTC footprint: public trade websockets from Coinbase + Kraken +
 * Bitstamp + Gemini (BTC-USD, no auth), aggregated into ONE ladder.
 * Taker side exact per venue: Coinbase `side` = maker (invert),
 * Kraken `side` = taker, Bitstamp `type` 0/1 = taker buy/sell,
 * Gemini `m` = buyer-is-maker (invert). Fail-open per venue: any
 * venue down never touches the others or the ES/NQ tastytrade feed.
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
 *   MV_ALLOWED_ORIGINS          comma list; default GitHub Pages + Railway page + local.
 */
'use strict';
const http = require('http');
const { WebSocketServer } = require('ws');

const PORT = process.env.PORT || 8080;
const MOCK = process.env.MV_RELAY_MOCK === '1';
const RELAY_TOKEN = process.env.MV_RELAY_TOKEN || '';
const ALLOWED_ORIGINS = (process.env.MV_ALLOWED_ORIGINS ||
  'https://fresh90211.github.io,https://marketvision.up.railway.app,http://localhost,http://127.0.0.1')
  .split(',').map(s => s.trim()).filter(Boolean);
const PRODUCTS = ['ES', 'NQ'];
const FP_PRODUCTS = ['ES', 'NQ', 'BTC'];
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
instruments.BTC = {
  contract: 'BTC-USD', streamerSymbol: null, expiration: null,
  bid: null, bidSize: null, ask: null, askSize: null,
  last: null, lastSize: null, dayVolume: null, tradeTimeMs: null,
  receivedAtMs: null, dayOpen: null, dayHigh: null, dayLow: null,
  prevClose: null, openInterest: null,
  candles1m: [], candleCount: 0, source: 'coinbase+kraken+bitstamp+gemini public trades',
};
const candleMaps = { ES: new Map(), NQ: new Map() };  // dxFeed Candle backfill: timeMs -> bar
const tickCandleMaps = { ES: new Map(), NQ: new Map() }; // relay-built from Trade ticks
/* Feed coverage segments (DXLink connected intervals). A gap overlapping
 * the 9:30-9:45 ET ORB window that dxFeed backfill did not fill makes the
 * exact ORB partial; the dashboard then labels it and falls back to the
 * seed/proxy ORB instead of marking levels from incomplete ticks. */
const feedSegments = [];        // closed {fromMs,toMs}
let openSegmentStartMs = null;
function segmentStart(atMs) {
  if (openSegmentStartMs == null) openSegmentStartMs = atMs || Date.now();
}
function segmentEnd(atMs) {
  if (openSegmentStartMs != null) {
    feedSegments.push({ fromMs: openSegmentStartMs, toMs: atMs || Date.now() });
    if (feedSegments.length > 200) feedSegments.splice(0, feedSegments.length - 200);
    openSegmentStartMs = null;
  }
}
function coverageSegments(nowMs) {
  const segs = feedSegments.slice();
  if (openSegmentStartMs != null)
    segs.push({ fromMs: openSegmentStartMs, toMs: nowMs || Date.now(), open: true });
  return segs;
}
function minuteCovered(t, nowMs) {
  return coverageSegments(nowMs).some(g => g.fromMs <= t && g.toMs >= t + 60000);
}
function mergedCandles(product, nowMs) {
  const dx = candleMaps[product], tk = tickCandleMaps[product];
  const times = [...new Set([...dx.keys(), ...tk.keys()])].sort((a, b) => a - b);
  return times.map(t => {
    const tickBar = tk.get(t), dxBar = dx.get(t);
    if (tickBar && (minuteCovered(t, nowMs) || !dxBar)) return tickBar;
    return dxBar || tickBar;
  });
}
function candleMeta(product, nowMs) {
  const segs = coverageSegments(nowMs);
  const gaps = [];
  for (let i = 1; i < segs.length; i++)
    if (segs[i].fromMs > segs[i - 1].toMs)
      gaps.push({ fromMs: segs[i - 1].toMs, toMs: segs[i].fromMs });
  const merged = mergedCandles(product, nowMs);
  return {
    source: 'exact CME 1m candles built in relay from tastytrade Trade ticks; ' +
      'dxFeed Candle backfill fills minutes the relay was not connected',
    coverageStartMs: segs.length ? segs[0].fromMs : null,
    segments: segs.slice(-20), gaps: gaps.slice(-20),
    tickMinutes: tickCandleMaps[product].size,
    backfillMinutes: candleMaps[product].size,
    mergedMinutes: merged.length,
    currentBarStartMs: merged.length ? merged[merged.length - 1][0] : null,
  };
}
function refreshCandles(product, nowMs) {
  const inst = instruments[product];
  const merged = mergedCandles(product, nowMs);
  inst.candles1m = merged.slice(-420);
  inst.candleCount = merged.length;
  inst.candleMeta = candleMeta(product, nowMs);
  inst.currentBar1m = merged.length ? merged[merged.length - 1] : null;
  return inst.candles1m;
}
function onTradeTick(product, price, size, atMs) {
  if (!tickCandleMaps[product] || price == null || !(price > 0) || !atMs) return null;
  const t = Math.floor(atMs / 60000) * 60000;
  const map = tickCandleMaps[product];
  const isNewMinute = !map.has(t) && map.size &&
    [...map.keys()].every(k => k < t);
  let bar = map.get(t);
  if (!bar) { bar = [t, price, price, price, price, 0, price]; map.set(t, bar); }
  bar[2] = Math.max(bar[2], price); bar[3] = Math.min(bar[3], price);
  bar[4] = price;
  const sz = size > 0 ? size : 0;
  if (sz > 0) {
    bar[6] = ((bar[6] || price) * bar[5] + price * sz) / (bar[5] + sz);
    bar[5] += sz;
  }
  if (map.size > 3000) for (const k of [...map.keys()].sort((a, b) => a - b)
      .slice(0, map.size - 3000)) map.delete(k);
  refreshCandles(product, Date.now());
  if (isNewMinute) {
    const prevT = Math.max(...[...map.keys()].filter(k => k < t));
    const prev = mergedCandles(product, Date.now()).find(b => b[0] === prevT);
    broadcast({ type: 'candleClose', asOfMs: Date.now(), symbol: product,
                candle: prev || map.get(prevT),
                candleMeta: instruments[product].candleMeta });
  }
  return bar;
}
const symbolToProduct = {};                            // streamer -> ES/NQ

function snapshot() {
  const nowMs = Date.now();
  for (const p of FP_PRODUCTS) instruments[p].footprint = footprintBlock(p, nowMs);
  for (const p of PRODUCTS) refreshCandles(p, nowMs);
  return {
    type: 'snapshot', asOfMs: Date.now(),
    source: 'tastytrade DXLink (dxFeed) exact CME front contract via Railway relay',
    provenance: 'Exact CME print via personal tastytrade read-only grant; ' +
      'display/headline only, no signal vote. Public redistribution ' +
      'rights not confirmed.',
    feed: { ...feed, ageMs: feed.lastEventAtMs ? Date.now() - feed.lastEventAtMs : null },
    instruments,
    absorptionLog: absorptionLog.slice(-20),
    footprintGrades: { summary: gradeSummary(), suppressed: { ...gradeSuppressed } },
    btcFeed: btcFeedBlock(),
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
      const fp = footprintBlock(p, Date.now());
      const fpChanged = fp.asOfMs !== markDirty._fpSent?.[p];
      (markDirty._fpSent ||= {})[p] = fp.asOfMs;
      updates[p] = { contract: i.contract, bid: i.bid, bidSize: i.bidSize,
        ask: i.ask, askSize: i.askSize, last: i.last, lastSize: i.lastSize,
        dayVolume: i.dayVolume, tradeTimeMs: i.tradeTimeMs,
        receivedAtMs: i.receivedAtMs, dayOpen: i.dayOpen,
        dayHigh: i.dayHigh, dayLow: i.dayLow, prevClose: i.prevClose,
        openInterest: i.openInterest,
        ...(PRODUCTS.includes(p)
          ? { candle1m: (refreshCandles(p, Date.now()), i.currentBar1m),
              candleMeta: i.candleMeta } : {}),
        ...(fpChanged ? { footprint: fp } : {}) };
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


/* ---------------- footprint / absorption (shadow, display only) -------- */
/*
 * Per-level classified volume from the Trade prints the relay already
 * receives. Aggressor side is INFERRED (quote rule vs prevailing
 * bid/ask, tick-rule fallback on a stale quote — same method as
 * tastytrade_collector.py), never an exchange aggressor flag.
 * FEED_SETUP acceptAggregationPeriod is 0.1s, so dxFeed may aggregate
 * prints inside 100ms windows: size sums per level stay valid, but
 * individual print count/timing is approximate. Labeled in payload.
 *
 * Absorption flags are a shadow/display read inspired by the
 * level + heavy one-sided contracts + price-doesn't-move framework.
 * NO vote, NO signal change, thresholds are uncalibrated priors.
 */
const QUOTE_STALE_MS = 5000;                 // older quote -> tick rule
const FP_BUCKET_PTS = { ES: 0.25, NQ: 1.0, BTC: 25 }; // bucket width
/* BTC bucket $25: at ~$50k that is 0.05% — 41-row ladder spans ~$1,025
   (~2%), wide enough to hold POC/VAH/VAL context through an hourly
   move; $10 would span only ~$410 and push value levels off-card. */
const FP_WINDOWS_S = [60, 300, 900];          // rolling 1m / 5m / 15m
const FP_MAX_PRINTS = 250000;                 // per product, rolling only
const FP_MAX_SESSION_LEVELS = 4000;           // per product
const FP_LEVELS_NEAR_LAST = 41;               // rows in payload ladder
const FP_CACHE_MS = 1000;                     // footprint recompute cadence
const ABSORPTION_LOG_MAX = 100;
const ABSORPTION_PRIORS = {                   // UNCALIBRATED priors
  minOneSidedContracts: { ES: 150, NQ: 100, BTC: 3 }, // BTC aggregated 4 venues (~$150k @ $50k; was 2 Coinbase-only)
  baselineMultiple: 3,        // x median per-level window volume
  dominanceShare: 0.65,       // trapped side share of classified vol
  maxProgressPts: { ES: 0.5, NQ: 2.0, BTC: 25 },  // ~zero favorable progress (BTC: 1 bucket)
  nearBuckets: 2,             // last price within this of the level
  cooldownMs: 60000,          // per product/side/level/window
  valueAreaShare: 0.70,
};
const absorptionLog = [];                     // bounded, newest last

/* ---- footprint evidence grading (Fresh Dec 27 2026, shadow/no vote) ----
 * Every FIRED absorption flag is graded off the relay's own subsequent
 * prints: entry/level/side, MFE/MAE (pts; BTC $), +15/+30/+60m move,
 * acceptance-through-level invalidation, outcome label. Cooldown-
 * suppressed re-fires are counted, not graded (flicker must not inflate
 * n). Relay memory is bounded; durability = footprint_grade_collector.py
 * polling GET /footprint-grades every 5m into footprint_grade_log.json
 * (spring_meter_logger pattern), which report_card.js reads. A relay
 * restart loses only flags not yet collected (<5m). Thresholds below
 * are uncalibrated priors, same status as ABSORPTION_PRIORS. */
const GRADE_HORIZONS_MIN = [15, 30, 60];
const GRADE_WORKED_MIN = { ES: 2, NQ: 8, BTC: 100 };   // favorable pts/$ by +60m
const GRADE_ACCEPT_PTS = { ES: 2, NQ: 10, BTC: 150 };  // trade this far through level = accepted, idea wrong
const GRADE_LOG_MAX = 500;
const gradeLog = [];             // fired flags, newest last
const gradeSuppressed = { ES: 0, NQ: 0, BTC: 0 };  // cooldown-suppressed count
let gradeSeq = 0;
function gradeOnFlag(alert) {
  const dir = alert.trapped === 'buyers' ? -1 : 1;  // trapped buyers -> short watch
  const g = { id: alert.product + '-' + alert.ts + '-' + (++gradeSeq),
    product: alert.product, trapped: alert.trapped, dir,
    level: alert.level, entry: alert.lastPrice, window: alert.window,
    buyVol: alert.buyVol, sellVol: alert.sellVol,
    ...(alert.buyUsd != null ? { buyUsd: alert.buyUsd, sellUsd: alert.sellUsd } : {}),
    firedAtMs: alert.ts, mfe: 0, mae: 0, mfeAtMs: null, maeAtMs: null,
    moves: {}, invalidatedAtMs: null, outcome: 'pending', shadow: true, vote: false };
  gradeLog.push(g);
  if (gradeLog.length > GRADE_LOG_MAX) gradeLog.splice(0, gradeLog.length - GRADE_LOG_MAX);
  return g;
}
function gradeOnTrade(product, price, atMs) {
  for (const g of gradeLog) {
    if (g.product !== product || g.outcome !== 'pending') continue;
    const fav = r2(g.dir * (price - g.entry));
    if (fav > g.mfe) { g.mfe = fav; g.mfeAtMs = atMs; }
    if (-fav > g.mae) { g.mae = r2(-fav); g.maeAtMs = atMs; }
    for (const h of GRADE_HORIZONS_MIN)
      if (g.moves['m' + h] == null && atMs >= g.firedAtMs + h * 60000)
        g.moves['m' + h] = fav;
    const accept = GRADE_ACCEPT_PTS[product] || 2;
    const through = g.trapped === 'buyers'
      ? price >= g.level + accept
      : price <= g.level - accept;
    if (through && g.invalidatedAtMs == null) {
      g.invalidatedAtMs = atMs; g.outcome = 'failed — accepted through level';
    } else if (g.moves.m60 != null) {
      g.outcome = g.moves.m60 >= (GRADE_WORKED_MIN[product] || 0)
        ? 'worked' : (g.moves.m60 <= -(GRADE_WORKED_MIN[product] || 0)
          ? 'failed — went the other way' : 'flat / no follow-through');
    }
  }
}
function gradeSummary() {
  const by = {};
  for (const p of ['ES', 'NQ', 'BTC']) {
    const done = gradeLog.filter(g => g.product === p && g.outcome !== 'pending');
    const worked = done.filter(g => g.outcome === 'worked').length;
    const avg = a => a.length ? r2(a.reduce((x, y) => x + y, 0) / a.length) : null;
    by[p] = { fired: gradeLog.filter(g => g.product === p).length,
      graded: done.length, worked,
      hitRate: done.length ? r2(100 * worked / done.length) : null,
      avgMfe: avg(done.map(g => g.mfe)), avgMae: avg(done.map(g => g.mae)),
      suppressed: gradeSuppressed[p] };
  }
  return by;
}
function footprintGradesBlock() {
  return { asOfMs: Date.now(), shadow: true, vote: false,
    note: 'uncalibrated priors; graded off relay prints; collector persists to footprint_grade_log.json',
    summary: gradeSummary(), suppressed: { ...gradeSuppressed },
    grades: gradeLog.slice(-200) };
}

function classifyTrade(price, bid, ask, quoteAgeMs, prevPrice, prevSide) {
  if (bid != null && ask != null && ask >= bid && bid > 0 &&
      quoteAgeMs != null && quoteAgeMs <= QUOTE_STALE_MS) {
    if (price >= ask) return { side: 'buy', method: 'quote' };
    if (price <= bid) return { side: 'sell', method: 'quote' };
    return { side: 'unknown', method: 'midpoint' };
  }
  if (prevPrice != null) {
    if (price > prevPrice) return { side: 'buy', method: 'tick' };
    if (price < prevPrice) return { side: 'sell', method: 'tick' };
    if (prevSide === 'buy' || prevSide === 'sell')
      return { side: prevSide, method: 'tick' };
  }
  return { side: 'unknown', method: 'unknown' };
}

const r2 = v => Math.round(v * 100) / 100;
const blankVol = () => ({ buy: 0, sell: 0, unknown: 0, total: 0 });
const r4 = v => Math.round(v * 10000) / 10000;
const volOut = v => ({ buy: r4(v.buy), sell: r4(v.sell), unknown: r4(v.unknown),
                       total: r4(v.total), delta: r4(v.buy - v.sell) });

class Footprint {
  constructor(product) {
    this.product = product;
    this.bucket = FP_BUCKET_PTS[product] || 0.25;
    this.resetSession(Date.now());
  }
  resetSession(nowMs) {
    this.sessionStartMs = nowMs;
    this.bid = null; this.ask = null; this.quoteAtMs = null;
    this.prevPrice = null; this.prevSide = null; this.lastPrice = null;
    this.prints = []; this.printsHead = 0; this.truncated = false;
    this.session = new Map();          // level -> vol
    this.methodVolume = { quote: 0, tick: 0, midpoint: 0, unknown: 0, taker: 0 };
    this.methodCount = { quote: 0, tick: 0, midpoint: 0, unknown: 0, taker: 0 };
    this.sessionDayUtc = this.product === 'BTC'
      ? new Date(nowMs).toISOString().slice(0, 10) : null;
    this.lastAlertAt = new Map();      // cooldown key -> ts
  }
  levelOf(price) { return r2(Math.floor(price / this.bucket) * this.bucket); }
  onQuote(bid, ask, atMs) {
    if (bid != null && ask != null && ask >= bid && bid > 0) {
      this.bid = bid; this.ask = ask; this.quoteAtMs = atMs;
    }
  }
  onTrade(price, size, atMs, exactSide) {
    if (price == null || size == null || size <= 0 || price <= 0) return null;
    // BTC session = UTC day: roll the profile at UTC midnight, keep
    // rolling prints so 1m/5m/15m windows survive the boundary.
    if (this.product === 'BTC') {
      const day = new Date(atMs).toISOString().slice(0, 10);
      if (this.sessionDayUtc && day !== this.sessionDayUtc) {
        this.session = new Map();
        this.sessionStartMs = Date.parse(day + 'T00:00:00Z');
      }
      this.sessionDayUtc = day;
    }
    const quoteAgeMs = this.quoteAtMs == null ? null : atMs - this.quoteAtMs;
    const { side, method } = (exactSide === 'buy' || exactSide === 'sell')
      ? { side: exactSide, method: 'taker' }
      : classifyTrade(price, this.bid, this.ask,
          quoteAgeMs, this.prevPrice, this.prevSide);
    this.methodVolume[method] += size;
    this.methodCount[method] += 1;
    const level = this.levelOf(price);
    let sv = this.session.get(level);
    if (!sv) { sv = blankVol(); this.session.set(level, sv); }
    sv[side] += size; sv.total += size;
    if (this.session.size > FP_MAX_SESSION_LEVELS) this.pruneSession();
    this.prints.push({ t: atMs, price, size, side, level });
    if (this.prints.length - this.printsHead > FP_MAX_PRINTS) {
      this.printsHead += this.prints.length - this.printsHead - FP_MAX_PRINTS;
      this.truncated = true;
    }
    if (this.printsHead > 20000) {
      this.prints = this.prints.slice(this.printsHead); this.printsHead = 0;
    }
    this.prevPrice = price;
    if (side === 'buy' || side === 'sell') this.prevSide = side;
    this.lastPrice = price;
    gradeOnTrade(this.product, price, atMs);
    return { side, method, level };
  }
  pruneSession() {
    // drop lowest-volume levels farthest from last price; POC area survives
    const rows = [...this.session.entries()].sort((a, b) =>
      (a[1].total - b[1].total) ||
      (Math.abs(b[0] - (this.lastPrice || 0)) -
       Math.abs(a[0] - (this.lastPrice || 0))));
    for (const [level] of rows.slice(0, this.session.size - FP_MAX_SESSION_LEVELS))
      this.session.delete(level);
  }
  profile() {
    const rows = [...this.session.entries()]
      .map(([price, v]) => ({ price, ...volOut(v) }))
      .sort((a, b) => a.price - b.price);
    const totalVolume = rows.reduce((s, r) => s + r.total, 0);
    if (!rows.length || !totalVolume)
      return { poc: null, vah: null, val: null, totalVolume: 0,
               levelsTraded: 0, nodes: [] };
    let pocIdx = 0;
    rows.forEach((r, i) => { if (r.total > rows[pocIdx].total) pocIdx = i; });
    // 70% value area expanding from POC toward the heavier neighbor
    let lo = pocIdx, hi = pocIdx, covered = rows[pocIdx].total;
    const target = totalVolume * ABSORPTION_PRIORS.valueAreaShare;
    while (covered < target && (lo > 0 || hi < rows.length - 1)) {
      const down = lo > 0 ? rows[lo - 1].total : -1;
      const up = hi < rows.length - 1 ? rows[hi + 1].total : -1;
      if (up >= down) { hi++; covered += rows[hi].total; }
      else { lo--; covered += rows[lo].total; }
    }
    // high-volume nodes: local maxima vs +/-2 buckets, top 8 by volume
    const byPrice = new Map(rows.map(r => [r.price, r]));
    const nodes = rows.filter(r => {
      for (let k = -2; k <= 2; k++) {
        if (!k) continue;
        const n = byPrice.get(r2(r.price + k * this.bucket));
        if (n && n.total > r.total) return false;
      }
      return r.total >= totalVolume * 0.01;
    }).sort((a, b) => b.total - a.total).slice(0, 8)
      .map(r => ({ price: r.price, total: r.total, buy: r.buy,
                   sell: r.sell, delta: r.delta }));
    return { poc: rows[pocIdx].price, vah: rows[hi].price,
             val: rows[lo].price, totalVolume,
             levelsTraded: rows.length, nodes };
  }
  compute(nowMs) {
    const cutoff = nowMs - FP_WINDOWS_S[2] * 1000;
    while (this.printsHead < this.prints.length &&
           this.prints[this.printsHead].t < cutoff) this.printsHead++;
    const winAgg = FP_WINDOWS_S.map(() => ({
      levels: new Map(), meta: new Map(), vol: blankVol(),
      first: null, last: null,
      high: null, low: null,
    }));
    for (let i = this.printsHead; i < this.prints.length; i++) {
      const pr = this.prints[i], ageS = (nowMs - pr.t) / 1000;
      FP_WINDOWS_S.forEach((w, wi) => {
        if (ageS > w) return;
        const a = winAgg[wi];
        let lv = a.levels.get(pr.level);
        if (!lv) { lv = blankVol(); a.levels.set(pr.level, lv); }
        lv[pr.side] += pr.size; lv.total += pr.size;
        let mt = a.meta.get(pr.level);
        if (!mt) { mt = { first: pr.price, firstT: pr.t,
                          last: pr.price, lastT: pr.t };
                   a.meta.set(pr.level, mt); }
        mt.last = pr.price; mt.lastT = pr.t;
        a.vol[pr.side] += pr.size; a.vol.total += pr.size;
        if (a.first == null) a.first = pr.price;
        a.last = pr.price;
        a.high = a.high == null ? pr.price : Math.max(a.high, pr.price);
        a.low = a.low == null ? pr.price : Math.min(a.low, pr.price);
      });
    }
    const prof = this.profile();
    const winNames = ['m1', 'm5', 'm15'];
    const windows = {};
    winAgg.forEach((a, wi) => {
      windows[winNames[wi]] = { ...volOut(a.vol),
        priceProgressPts: a.first == null ? null : r2(a.last - a.first),
        high: a.high, low: a.low };
    });
    // ladder: levels near last price, highest first (footprint visual)
    const levels = [];
    if (this.lastPrice != null) {
      const center = this.levelOf(this.lastPrice);
      const half = Math.floor(FP_LEVELS_NEAR_LAST / 2);
      for (let k = half; k >= -half; k--) {
        const price = r2(center + k * this.bucket);
        const row = { price };
        winAgg.forEach((a, wi) => {
          row[winNames[wi]] = volOut(a.levels.get(price) || blankVol());
        });
        row.session = volOut(this.session.get(price) || blankVol());
        row.isPoc = price === prof.poc;
        row.isVah = price === prof.vah;
        row.isVal = price === prof.val;
        row.isNode = prof.nodes.some(n => n.price === price);
        levels.push(row);
      }
    }
    const active = this.detectAbsorption(nowMs, winAgg, winNames, prof);
    const classified = this.methodVolume.quote + this.methodVolume.tick +
      this.methodVolume.taker;
    const methodTotal = classified + this.methodVolume.midpoint +
      this.methodVolume.unknown;
    return {
      asOfMs: nowMs, bucketPts: this.bucket, lastPrice: this.lastPrice,
      sessionStartMs: this.sessionStartMs, truncated: this.truncated,
      methodVolume: { ...this.methodVolume },
      methodCount: { ...this.methodCount },
      classifiedPct: methodTotal ? r2(100 * classified / methodTotal) : null,
      windows, levels, profile: prof,
      venue: this.product === 'BTC'
        ? 'Coinbase + Kraken + Bitstamp + Gemini BTC-USD (aggregated)'
        : 'CME via tastytrade',
      sideSource: this.product === 'BTC'
        ? 'exact taker side per venue (Coinbase/Gemini maker fields inverted)'
        : 'inferred aggressor (quote/tick rule)',
      sessionLabel: this.product === 'BTC'
        ? 'UTC day (from relay connect if later)'
        : 'since relay connect',
      absorption: { active, shadow: true, vote: false,
        note: this.product === 'BTC'
          ? 'uncalibrated priors (rechecked for 4-venue aggregated volume); ' +
            'exact taker side; closer to the Kalshi composite index but ' +
            'not the settlement index itself'
          : 'uncalibrated priors; inferred aggressor (quote/tick rule); ' +
            '0.1s feed aggregation may merge prints, size sums valid' },
    };
  }
  detectAbsorption(nowMs, winAgg, winNames, prof) {
    const active = [];
    if (this.lastPrice == null) return active;
    const candidates = new Set(prof.nodes.map(n => n.price));
    for (const p of [prof.poc, prof.vah, prof.val])
      if (p != null) candidates.add(p);
    if (!candidates.size) return active;
    const P = ABSORPTION_PRIORS;
    winAgg.forEach((a, wi) => {
      if (a.first == null) return;
      const totals = [...a.levels.values()].map(v => v.total)
        .filter(t => t > 0).sort((x, y) => x - y);
      if (!totals.length) return;
      const median = totals[Math.floor(totals.length / 2)];
      const heavyBar = Math.max(P.minOneSidedContracts[this.product] || 100,
                                P.baselineMultiple * median);
      for (const level of candidates) {
        if (Math.abs(this.lastPrice - (level + this.bucket / 2)) >
            P.nearBuckets * this.bucket + this.bucket / 2) continue;
        const lv = a.levels.get(level);
        if (!lv) continue;
        // progress measured on prints near THIS level, so background
        // flow elsewhere in the window cannot mask a trapped side
        let firstNear = null, firstT = Infinity,
            lastNear = null, lastT = -Infinity;
        for (let k = -P.nearBuckets; k <= P.nearBuckets; k++) {
          const mt = a.meta.get(r2(level + k * this.bucket));
          if (!mt) continue;
          if (mt.firstT < firstT) { firstT = mt.firstT; firstNear = mt.first; }
          if (mt.lastT > lastT) { lastT = mt.lastT; lastNear = mt.last; }
        }
        if (firstNear == null) continue;
        const progress = lastNear - firstNear;
        const classified = lv.buy + lv.sell;
        if (!classified) continue;
        let trapped = null;
        if (lv.buy >= heavyBar && lv.buy / classified >= P.dominanceShare &&
            progress <= P.maxProgressPts[this.product]) trapped = 'buyers';
        else if (lv.sell >= heavyBar &&
                 lv.sell / classified >= P.dominanceShare &&
                 progress >= -P.maxProgressPts[this.product]) trapped = 'sellers';
        if (!trapped) continue;
        const alert = { product: this.product, trapped, level,
          buyVol: r4(lv.buy), sellVol: r4(lv.sell), window: winNames[wi],
          ...(this.product === 'BTC' ? {
            buyUsd: Math.round(lv.buy * level),
            sellUsd: Math.round(lv.sell * level) } : {}),
          priceProgressPts: r2(progress), heavyBar: r2(heavyBar),
          lastPrice: this.lastPrice, ts: nowMs, shadow: true };
        active.push(alert);
        const key = [this.product, trapped, level, winNames[wi]].join('|');
        if (nowMs - (this.lastAlertAt.get(key) || 0) >= P.cooldownMs) {
          this.lastAlertAt.set(key, nowMs);
          absorptionLog.push(alert);
          gradeOnFlag(alert);
          if (absorptionLog.length > ABSORPTION_LOG_MAX)
            absorptionLog.splice(0, absorptionLog.length - ABSORPTION_LOG_MAX);
        } else gradeSuppressed[this.product]++;
      }
    });
    return active;
  }
}

const footprints = { ES: new Footprint('ES'), NQ: new Footprint('NQ'),
                     BTC: new Footprint('BTC') };
const fpCache = {};   // product -> {atMs, block}
function footprintBlock(product, nowMs) {
  const c = fpCache[product];
  if (c && nowMs - c.atMs < FP_CACHE_MS) return c.block;
  const block = footprints[product].compute(nowMs);
  if (product === 'BTC') block.venues = btcVenuesBlock();
  fpCache[product] = { atMs: nowMs, block };
  return block;
}

/* ---------------- candle handling --------------------------------------- */
function onCandle(product, ev) {
  const t = num(ev.time), o = num(ev.open), h = num(ev.high),
        l = num(ev.low), c = num(ev.close);
  if (t == null || o == null || h == null || l == null || c == null || c <= 0) return;
  const bar = [Math.trunc(t), o, h, l, c, num(ev.volume) || 0, num(ev.vwap)];
  const map = candleMaps[product];
  const prevT = map.size ? Math.max(...map.keys()) : null;
  const isNewMinute = !map.has(bar[0]) && prevT != null && bar[0] > prevT;
  if (isNewMinute) {
    broadcast({ type: 'candleClose', asOfMs: Date.now(), symbol: product,
                candle: mergedCandles(product, Date.now())
                  .find(b => b[0] === prevT) || map.get(prevT),
                candleMeta: candleMeta(product, Date.now()) });
  }
  map.set(bar[0], bar);
  if (map.size > 3000) for (const k of [...map.keys()].sort((a, b) => a - b)
      .slice(0, map.size - 3000)) map.delete(k);
  refreshCandles(product, Date.now());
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

/* Candle backfill start (Dec 28 fix): prior-day 9:25 ET asked dxFeed for
 * ~1800 bars after every restart; backfill arrived sparse (100-min
 * spacing) and never filled today's 9:30-9:45 ORB window before the
 * next restart. Only today matters (ORB + 63m absorption lookback):
 * start at today's 9:25 ET on weekdays, capped to last 8 hours. */
function historyFromMs() {
  const now = new Date();
  const et = new Date(now.toLocaleString('en-US', { timeZone: 'America/New_York' }));
  const dow = et.getDay();
  if (dow >= 1 && dow <= 5 && (et.getHours() > 9 ||
      (et.getHours() === 9 && et.getMinutes() >= 25))) {
    et.setHours(9, 25, 0, 0);
  } else {
    et.setDate(et.getDate() - 1); et.setHours(9, 25, 0, 0);
  }
  // convert ET wall time back to epoch via the offset at that moment
  const asUtc = Date.UTC(et.getFullYear(), et.getMonth(), et.getDate(), 9, 25);
  const etAtUtc = new Date(new Date(asUtc)
    .toLocaleString('en-US', { timeZone: 'America/New_York' }));
  return Math.max(asUtc + (asUtc - etAtUtc.getTime()), Date.now() - 8 * 3600000);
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
      footprints[product].onQuote(inst.bid, inst.ask, receivedMs);
      inst.receivedAtMs = receivedMs; markDirty(product);
    } else if (label === 'Trade') {
      inst.last = num(ev.price); inst.lastSize = num(ev.size);
      footprints[product].onTrade(inst.last, inst.lastSize, receivedMs);
      inst.dayVolume = num(ev.dayVolume);
      inst.tradeTimeMs = num(ev.time) ? Math.trunc(num(ev.time)) : null;
      onTradeTick(product, inst.last, inst.lastSize,
        inst.tradeTimeMs && Math.abs(receivedMs - inst.tradeTimeMs) < 300000
          ? inst.tradeTimeMs : receivedMs);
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
      else if (feed._ws === ws) {
        feed._ws = null; segmentEnd(Date.now());
        scheduleReconnect('DXLink closed (code ' + ev.code + ')');
      }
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
      if (footprints[p].contract !== contracts[p].symbol) {
        footprints[p].contract = contracts[p].symbol;
        footprints[p].resetSession(Date.now());
      }
    }
    const { token, url } = await quoteToken(accessToken);
    const ws = await connectDxLink(url, token, contracts);
    feed._ws = ws;
    feed.connectedAtMs = Date.now();
    segmentStart(feed.connectedAtMs);
    backoffMs = 1000;
    setFeed('up', 'DXLink live: ' +
      PRODUCTS.map(p => p + ' ' + instruments[p].contract).join(', '));
    broadcast(snapshot());
  } catch (err) {
    scheduleReconnect(sanitize(err.message));
  }
}

/* ---------------- BTC footprint feeds: 4 public venues, no auth -------- */
/* Aggregated into ONE BTC ladder. Taker semantics (official docs +
 * live smoke Dec 27 2026):
 *  - Coinbase market_trades: `side` = MAKER side -> invert.
 *  - Kraken v2 trade: `side` = side of the TAKER order -> as-is.
 *  - Bitstamp live_trades: `type` 0=buy / 1=sell = TAKER -> as-is
 *    (docs don't name the side; verified vs resting orders/mid).
 *  - Gemini btcusd@trade: `m` = buyer is maker -> invert
 *    (m=true taker sell, m=false taker buy; cross-checked vs the
 *    archived v1 makerSide ask/bid on the same prints).
 * Fail-open per venue; MV_BTC_FEED=off disables all four. */
const BTC_VENUES = {
  coinbase: { label: 'Coinbase', url: 'wss://advanced-trade-ws.coinbase.com' },
  kraken:   { label: 'Kraken',   url: 'wss://ws.kraken.com/v2' },
  bitstamp: { label: 'Bitstamp', url: 'wss://ws.bitstamp.net' },
  gemini:   { label: 'Gemini',   url: 'wss://ws.gemini.com' },
};
const btcVenues = {};
for (const [key, v] of Object.entries(BTC_VENUES))
  btcVenues[key] = { label: v.label, status: 'starting', detail: 'connecting',
    connectedAtMs: null, lastEventAtMs: null, lastPrintAtMs: null,
    reconnects: 0, trades: 0, sessionVolume: 0, _backoffMs: 1000, _timer: null };
let btcSessionDayUtc = new Date().toISOString().slice(0, 10);
function btcVenuesBlock() {
  const now = Date.now();
  const total = Object.values(btcVenues)
    .reduce((sum, v) => sum + v.sessionVolume, 0);
  const out = {};
  for (const [key, v] of Object.entries(btcVenues))
    out[key] = { label: v.label, status: v.status, detail: v.detail,
      connectedAtMs: v.connectedAtMs, trades: v.trades,
      reconnects: v.reconnects,
      sessionVolume: r4(v.sessionVolume),
      sessionSharePct: total ? r2(100 * v.sessionVolume / total) : null,
      lastPrintAgeMs: v.lastPrintAtMs ? now - v.lastPrintAtMs : null,
      lastEventAgeMs: v.lastEventAtMs ? now - v.lastEventAtMs : null };
  return out;
}
function btcFeedBlock() {
  const vs = Object.values(btcVenues);
  const up = vs.filter(v => v.status === 'up' || v.status === 'mock');
  const lastEventAtMs = Math.max(0, ...vs.map(v => v.lastEventAtMs || 0)) || null;
  return {
    status: up.length ? (up[0].status === 'mock' ? 'mock' : 'up')
      : vs.every(v => v.status === 'off') ? 'off' : 'down',
    detail: vs.map(v => v.label + ' ' + v.status).join(' · '),
    venuesUp: up.length, venuesTotal: vs.length,
    trades: vs.reduce((n, v) => n + v.trades, 0),
    lastEventAtMs,
    ageMs: lastEventAtMs ? Date.now() - lastEventAtMs : null,
    venues: btcVenuesBlock(),
  };
}
const btcFeed = { get status() { return btcFeedBlock().status; },
                  get detail() { return btcFeedBlock().detail; } };
function setVenue(key, status, detail) {
  const v = btcVenues[key];
  if (v.status !== status || v.detail !== detail) {
    v.status = status; v.detail = detail;
    log('btcFeed', v.label, status, '-', detail);
  }
}
function onBtcTrade(venueKey, price, size, atMs, taker) {
  if (price == null || size == null || size <= 0 || price <= 0) return;
  if (taker !== 'buy' && taker !== 'sell') return;
  const day = new Date(atMs).toISOString().slice(0, 10);
  if (day !== btcSessionDayUtc) {          // UTC-day session rollover
    btcSessionDayUtc = day;
    for (const v of Object.values(btcVenues)) v.sessionVolume = 0;
  }
  footprints.BTC.onTrade(price, size, atMs, taker);
  const i = instruments.BTC;
  i.last = price; i.lastSize = size; i.tradeTimeMs = atMs;
  i.receivedAtMs = Date.now();
  const v = btcVenues[venueKey];
  v.lastEventAtMs = Date.now(); v.lastPrintAtMs = Date.now();
  v.trades++; v.sessionVolume += size;
  markDirty('BTC');
}
function onCoinbaseTrade(t) {
  // Coinbase `side` = MAKER side; aggressor/taker is the opposite.
  const taker = t.side === 'SELL' ? 'buy' : t.side === 'BUY' ? 'sell' : null;
  onBtcTrade('coinbase', num(t.price), num(t.size),
             Date.parse(t.time) || Date.now(), taker);
}
function onKrakenTrade(t) {
  // Kraken `side` = side of the taker order, as-is.
  onBtcTrade('kraken', num(t.price), num(t.qty),
             Date.parse(t.timestamp) || Date.now(), t.side);
}
function onBitstampTrade(d) {
  // Bitstamp `type`: 0 = taker buy, 1 = taker sell.
  const taker = d.type === 0 ? 'buy' : d.type === 1 ? 'sell' : null;
  const atMs = d.microtimestamp ? Math.floor(num(d.microtimestamp) / 1000)
    : (num(d.timestamp) ? num(d.timestamp) * 1000 : Date.now());
  onBtcTrade('bitstamp', num(d.price_str ?? d.price),
             num(d.amount_str ?? d.amount), atMs, taker);
}
function onGeminiTrade(t) {
  // Gemini `m` = buyer is maker; taker is the opposite.
  const taker = t.m === true ? 'sell' : t.m === false ? 'buy' : null;
  const atMs = t.E ? Math.floor(t.E / 1e6) : Date.now();
  onBtcTrade('gemini', num(t.p), num(t.q), atMs, taker);
}
const BTC_SUBSCRIBE = {
  coinbase: ws => {
    ws.send(JSON.stringify({ type: 'subscribe',
      product_ids: ['BTC-USD'], channel: 'market_trades' }));
    ws.send(JSON.stringify({ type: 'subscribe', channel: 'heartbeats' }));
  },
  kraken: ws => ws.send(JSON.stringify({ method: 'subscribe',
    params: { channel: 'trade', symbol: ['BTC/USD'], snapshot: false } })),
  bitstamp: ws => ws.send(JSON.stringify({ event: 'bts:subscribe',
    data: { channel: 'live_trades_btcusd' } })),
  gemini: ws => ws.send(JSON.stringify({ method: 'SUBSCRIBE',
    params: ['btcusd@trade'], id: 1 })),
};
function onVenueMessage(key, ws, msg) {
  let j; try { j = JSON.parse(msg.data); } catch { return; }
  const v = btcVenues[key];
  v.lastEventAtMs = Date.now();
  if (key === 'coinbase') {
    if (j.channel !== 'market_trades') return;
    for (const e of j.events || []) {
      if (e.type !== 'update') continue;   // skip subscribe snapshot
      for (const t of e.trades || []) onCoinbaseTrade(t);
    }
  } else if (key === 'kraken') {
    if (j.channel !== 'trade' || j.type !== 'update') return;
    for (const t of j.data || []) onKrakenTrade(t);
  } else if (key === 'bitstamp') {
    if (j.event === 'bts:request_reconnect') { try { ws.close(); } catch {} return; }
    if (j.event === 'trade' && j.data) onBitstampTrade(j.data);
  } else if (key === 'gemini') {
    if (j.s && j.p && j.q) onGeminiTrade(j);
  }
}
function connectVenue(key) {
  const v = btcVenues[key];
  let ws;
  try { ws = new WebSocket(BTC_VENUES[key].url); }
  catch (e) { scheduleVenueReconnect(key, 'socket error'); return; }
  let opened = false;
  const openTimer = setTimeout(() => {
    if (!opened) { try { ws.close(); } catch {} }
  }, 15000);
  ws.onopen = () => {
    opened = true; clearTimeout(openTimer);
    BTC_SUBSCRIBE[key](ws);
    v.connectedAtMs = Date.now(); v._backoffMs = 1000;
    setVenue(key, 'up', v.label + ' BTC-USD trades live');
  };
  ws.onmessage = msg => onVenueMessage(key, ws, msg);
  ws.onerror = () => { /* onclose follows */ };
  ws.onclose = ev => {
    clearTimeout(openTimer);
    scheduleVenueReconnect(key, 'closed (code ' + ev.code + ')');
  };
}
function scheduleVenueReconnect(key, reason) {
  const v = btcVenues[key];
  if (v._timer) return;
  setVenue(key, 'down', reason + ' — reconnecting; other venues unaffected');
  v.reconnects++;
  const wait = Math.min(60000, v._backoffMs) + Math.random() * 1000;
  v._backoffMs = Math.min(60000, v._backoffMs * 2);
  v._timer = setTimeout(() => { v._timer = null; connectVenue(key); }, wait);
}
function startBtcFeed() {
  if (process.env.MV_BTC_FEED === 'off') {
    for (const key of Object.keys(BTC_VENUES))
      setVenue(key, 'off', 'disabled by MV_BTC_FEED=off');
    return;
  }
  if (MOCK) { startMockBtc(); return; }
  for (const key of Object.keys(BTC_VENUES)) connectVenue(key);
}
function startMockBtc() {
  for (const key of Object.keys(BTC_VENUES))
    setVenue(key, 'mock', 'synthetic BTC mock (MV_RELAY_MOCK=1)');
  const keys = Object.keys(BTC_VENUES);
  let px = 50200, n = 0;
  setInterval(() => {
    px += (Math.random() - 0.48) * 8;
    const taker = Math.random() < 0.5 ? 'buy' : 'sell';
    onBtcTrade(keys[n++ % keys.length],
      Math.round(px * 100) / 100,
      Math.round((0.01 + Math.random() * 0.4) * 10000) / 10000,
      Date.now(), taker);
  }, 700);
}

/* ---------------- mock feed (local test only) ---------------------------- */
function startMock() {
  segmentStart(Date.now());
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
      i.bid = px[p] - step; i.ask = px[p] + step;
      i.bidSize = 10; i.askSize = 12;
      footprints[p].onQuote(i.bid, i.ask, now);
      const roll = Math.random();
      i.last = roll < 0.45 ? i.ask : roll < 0.9 ? i.bid : px[p];
      i.lastSize = 1 + Math.floor(Math.random() * 9);
      footprints[p].onTrade(i.last, i.lastSize, now);
      i.dayVolume = (i.dayVolume || 100000) + i.lastSize;
      i.tradeTimeMs = now; i.receivedAtMs = now;
      feed.lastEventAtMs = now;
      onTradeTick(p, i.last, i.lastSize, now);
      markDirty(p);
    }
    curMinute = minute();
  }, 500);
}

/* stale watchdog: label, never fake freshness */
if (require.main === module) setInterval(() => {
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
      candles: Object.fromEntries(PRODUCTS.map(p => {
        refreshCandles(p, Date.now());
        const m = instruments[p].candleMeta;
        return [p, { minutes: m.mergedMinutes, tickMinutes: m.tickMinutes,
          backfillMinutes: m.backfillMinutes,
          coverageStartMs: m.coverageStartMs, gaps: m.gaps.length,
          currentBarStartMs: m.currentBarStartMs }];
      })),
      btcFeed: btcFeedBlock().status, btcFeedDetail: btcFeedBlock().detail,
      btcLastEventAgeMs: btcFeedBlock().ageMs,
      btcVenues: btcVenuesBlock(),
      note: feed.status === 'up' || feed.status === 'mock'
        ? 'live ticks flowing' :
        'feed down/stale — dashboard keeps GitHub seed + exact_cme.json polling',
    }));
  }
  if (path === '/footprint-grades') {
    res.writeHead(200, { 'Content-Type': 'application/json', ...cors });
    return res.end(JSON.stringify(footprintGradesBlock()));
  }
  if (path === '/snapshot') {
    res.writeHead(200, { 'Content-Type': 'application/json', ...cors });
    return res.end(JSON.stringify(snapshot()));
  }
  res.writeHead(200, { 'Content-Type': 'text/plain', ...cors });
  res.end('Market Vision relay. GET /health, GET /snapshot, GET /footprint-grades, WS /ws\n');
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
if (require.main === module) setInterval(() => {
  for (const ws of clients) {
    if (ws.readyState !== 1) { clients.delete(ws); continue; }
    try { ws.ping(); } catch { clients.delete(ws); }
  }
}, 30000);

if (require.main === module) {
  process.on('uncaughtException', e => log('uncaught (kept alive):', sanitize(e && e.message)));
  process.on('unhandledRejection', e => log('unhandled rejection (kept alive):', sanitize(e && e.message)));
  server.listen(PORT, () => {
    log('relay listening on :' + PORT, MOCK ? '(MOCK feed)' : '');
    startFeed();
    startBtcFeed();
  });
}
module.exports = { classifyTrade, Footprint, footprints, footprintBlock,
                   ABSORPTION_PRIORS, absorptionLog, snapshot, instruments,
                   onCoinbaseTrade, onKrakenTrade, onBitstampTrade,
                   onGeminiTrade, onBtcTrade, btcFeed, btcVenues,
                   btcFeedBlock, btcVenuesBlock, gradeLog, gradeSuppressed, gradeOnFlag,
                   gradeOnTrade, gradeSummary, footprintGradesBlock,
                   onTradeTick, onCandle, mergedCandles, candleMeta,
                   refreshCandles, segmentStart, segmentEnd,
                   tickCandleMaps, candleMaps, feedSegments };
