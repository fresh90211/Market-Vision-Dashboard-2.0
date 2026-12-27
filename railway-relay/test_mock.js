'use strict';
/* Local smoke test: mock feed ticks + health + no-creds feed-down fallback. */
const { spawn } = require('child_process');
const WebSocket = require('ws');
const sleep = ms => new Promise(r => setTimeout(r, ms));
let failures = 0;
const check = (name, ok, extra) => {
  console.log((ok ? 'PASS' : 'FAIL'), name, extra || '');
  if (!ok) failures++;
};

async function run(port, env) {
  const proc = spawn('node', ['server.js'], {
    cwd: __dirname, env: { ...process.env, PORT: String(port), ...env },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let out = '';
  proc.stdout.on('data', d => { out += d; });
  proc.stderr.on('data', d => { out += d; });
  await sleep(1200);
  return { proc, out: () => out };
}


/* ---- unit: footprint classification / buckets / POC / absorption ---- */
const { classifyTrade, Footprint, onCoinbaseTrade, onKrakenTrade,
        onBitstampTrade, onGeminiTrade, footprints, btcVenuesBlock,
        btcFeedBlock, gradeLog, gradeSuppressed, gradeOnFlag, gradeOnTrade,
        gradeSummary, onTradeTick, onCandle, mergedCandles, candleMeta,
        segmentStart, segmentEnd } = require('./server.js');
check('classify buy at ask (quote)',
  classifyTrade(100, 99.75, 100, 100, 99.5, 'sell').side === 'buy');
check('classify sell at bid (quote)',
  classifyTrade(99.75, 99.75, 100, 100, 100, 'buy').side === 'sell');
check('classify inside spread = unknown/midpoint',
  classifyTrade(99.9, 99.75, 100, 100, 99.5, 'buy').method === 'midpoint');
check('classify stale quote -> tick rule up = buy',
  classifyTrade(101, 99.75, 100, 6000, 100, 'sell').method === 'tick' &&
  classifyTrade(101, 99.75, 100, 6000, 100, 'sell').side === 'buy');
check('classify stale quote, equal tick carries prior side',
  classifyTrade(100, 99.75, 100, 6000, 100, 'sell').side === 'sell');

/* scenario builder: session node at 27900 built 20m ago (outside rolling
   windows), then recent flow. NQ bucket = 1pt. */
function scenario(recent) {
  const fp = new Footprint('NQ');
  const t0 = 1700000000000;
  fp.resetSession(t0 - 30 * 60000);
  const old = t0 - 20 * 60000;
  fp.onQuote(27899.75, 27900, old);
  for (let i = 0; i < 25; i++) fp.onTrade(27900, 10, old + i);   // 250 buy
  fp.onQuote(27900, 27900.25, old + 100);
  for (let i = 0; i < 25; i++) fp.onTrade(27900, 10, old + 100 + i); // 250 sell
  for (const lv of [27890, 27895, 27905, 27910]) {               // thin levels
    fp.onQuote(lv - 0.25, lv, old + 200);
    fp.onTrade(lv, 5, old + 200);
  }
  recent(fp, t0);
  return fp.compute(t0);
}
const trapped = scenario((fp, t0) => {
  // small background levels inside 5m window (baseline median stays low)
  for (const lv of [27896, 27898, 27902, 27904]) {
    fp.onQuote(lv - 0.25, lv, t0 - 240000);
    fp.onTrade(lv, 4, t0 - 240000);
  }
  // 300 contracts bought at the 27900 lid, price ends where it started
  fp.onQuote(27899.75, 27900, t0 - 120000);
  for (let i = 0; i < 20; i++) fp.onTrade(27900, 15, t0 - 120000 + i * 1000);
  fp.onQuote(27900, 27900.25, t0 - 1000);
  fp.onTrade(27900, 5, t0 - 1000);  // tiny sell, last back at level
});
check('session POC at built node', trapped.profile.poc === 27900,
  'poc=' + trapped.profile.poc);
check('VAH/VAL bracket POC',
  trapped.profile.vah >= 27900 && trapped.profile.val <= 27900,
  `vah=${trapped.profile.vah} val=${trapped.profile.val}`);
check('node detected at 27900',
  trapped.profile.nodes.some(n => n.price === 27900));
const lidRow = trapped.levels.find(r => r.price === 27900);
check('per-level m5 bucket: 300 bought at lid',
  lidRow && lidRow.m5.buy === 300 && lidRow.session.buy === 550,
  lidRow && JSON.stringify(lidRow.m5));
check('method counts tracked (quote rule dominant)',
  trapped.methodVolume.quote > 0 && trapped.classifiedPct > 90,
  'classifiedPct=' + trapped.classifiedPct);
check('absorption fires: trapped buyers at lid',
  trapped.absorption.active.some(a => a.trapped === 'buyers' &&
    a.level === 27900 && a.buyVol === 300),
  JSON.stringify(trapped.absorption.active));

const breakout = scenario((fp, t0) => {
  // heavy buying WITH progress: price rips 27900 -> 27924 through the node
  let px = 27900;
  for (let i = 0; i < 24; i++) {
    fp.onQuote(px - 0.25, px, t0 - 120000 + i * 4000);
    fp.onTrade(px, 15, t0 - 120000 + i * 4000);
    px += 1;
  }
});
check('absorption does NOT fire on breakout with progress',
  breakout.absorption.active.length === 0,
  JSON.stringify(breakout.absorption.active));
check('breakout m5 progress recorded',
  breakout.windows.m5.priceProgressPts >= 20,
  'progress=' + breakout.windows.m5.priceProgressPts);

/* ---- unit: BTC footprint (exact taker side, $25 buckets, UTC session) ---- */
{
  const fp = new Footprint('BTC');
  const t0 = Date.parse('2026-12-27T18:00:00Z');
  fp.resetSession(t0 - 30 * 60000);
  // session node at 50200 built 20m ago: 10 BTC bought + 10 sold (exact side)
  const old = t0 - 20 * 60000;
  for (let i = 0; i < 20; i++) fp.onTrade(50210, 0.5, old + i, 'buy');
  for (let i = 0; i < 20; i++) fp.onTrade(50210, 0.5, old + 100 + i, 'sell');
  for (const lv of [50110, 50160, 50260, 50310])
    fp.onTrade(lv, 0.2, old + 200, 'buy');
  // recent: 3 BTC taker-bought into the 50200 lid, price goes nowhere
  for (const lv of [50060, 50110, 50310, 50360])
    fp.onTrade(lv, 0.1, t0 - 240000, 'buy');
  for (let i = 0; i < 12; i++)
    fp.onTrade(50210, 0.25, t0 - 120000 + i * 5000, 'buy');
  fp.onTrade(50205, 0.05, t0 - 1000, 'sell');
  const b = fp.compute(t0);
  check('BTC bucket is $25', b.bucketPts === 25);
  check('BTC session POC at 50200 node', b.profile.poc === 50200,
    'poc=' + b.profile.poc);
  const lid = b.levels.find(r => r.price === 50200);
  check('BTC per-level m5: 3 BTC bought at lid',
    lid && lid.m5.buy === 3 && lid.session.buy === 13,
    lid && JSON.stringify(lid.m5));
  check('BTC exact taker classification 100%',
    b.methodVolume.taker > 0 && b.classifiedPct === 100,
    JSON.stringify(b.methodVolume));
  check('BTC absorption fires: trapped buyers + USD notional',
    b.absorption.active.some(a => a.trapped === 'buyers' &&
      a.level === 50200 && a.buyVol === 3 && a.buyUsd === 150600),
    JSON.stringify(b.absorption.active));
  check('BTC venue/session labels honest (4 venues)',
    /Coinbase \+ Kraken \+ Bitstamp \+ Gemini/.test(b.venue) &&
    /UTC day/.test(b.sessionLabel) && /exact taker/.test(b.sideSource) &&
    /not the settlement index/.test(b.absorption.note));
  // UTC-day rollover: next-day print resets profile, keeps rolling window
  fp.onTrade(50300, 0.1, Date.parse('2026-12-28T00:01:00Z'), 'buy');
  const b2 = fp.compute(Date.parse('2026-12-28T00:01:00Z'));
  check('BTC UTC-day session rollover resets profile',
    b2.sessionStartMs === Date.parse('2026-12-28T00:00:00Z') &&
    b2.profile.totalVolume === 0.1,
    'start=' + new Date(b2.sessionStartMs).toISOString() +
    ' vol=' + b2.profile.totalVolume);
  // Coinbase maker-side inversion: side SELL (maker) = taker buy
  const before = footprints.BTC.compute(Date.now()).windows.m15.buy;
  onCoinbaseTrade({ price: '50210', size: '0.5', side: 'SELL',
    time: new Date().toISOString() });
  onCoinbaseTrade({ price: '50210', size: '0.25', side: 'BUY',
    time: new Date().toISOString() });
  const after = footprints.BTC.compute(Date.now()).windows.m15;
  check('Coinbase maker side inverted to exact taker side',
    Math.abs(after.buy - before - 0.5) < 1e-9 && after.sell >= 0.25,
    JSON.stringify(after));
  // Kraken side = taker as-is; Bitstamp type 0/1 = taker buy/sell;
  // Gemini m = buyer-is-maker, inverted.
  const b4 = footprints.BTC.compute(Date.now()).windows.m15;
  onKrakenTrade({ side: 'buy', price: 50210, qty: 0.4,
    timestamp: new Date().toISOString() });
  onBitstampTrade({ type: 1, price_str: '50210', amount_str: '0.3',
    microtimestamp: String(Date.now() * 1000) });
  onGeminiTrade({ p: '50210', q: '0.2', m: true, E: Date.now() * 1e6 });
  onGeminiTrade({ p: '50210', q: '0.1', m: false, E: Date.now() * 1e6 });
  const a4 = footprints.BTC.compute(Date.now()).windows.m15;
  check('Kraken/Bitstamp/Gemini taker semantics aggregate into one ladder',
    Math.abs(a4.buy - b4.buy - 0.5) < 1e-9 &&
    Math.abs(a4.sell - b4.sell - 0.5) < 1e-9,
    JSON.stringify({ b4, a4 }));
  const vb = btcVenuesBlock();
  check('per-venue status + session share present',
    ['coinbase','kraken','bitstamp','gemini'].every(k =>
      vb[k] && vb[k].sessionVolume > 0 && vb[k].sessionSharePct > 0 &&
      vb[k].lastPrintAgeMs != null) &&
    Math.abs(Object.values(vb).reduce((n,v)=>n+v.sessionSharePct,0)-100) < 0.1,
    JSON.stringify(vb));
  check('btcFeedBlock aggregates venues',
    btcFeedBlock().venuesTotal === 4 && btcFeedBlock().trades >= 6);
}

/* ---- unit: tick-built 1m candles + backfill merge + coverage gaps ---- */
{
  const t0 = Date.parse('2026-12-28T14:30:00Z'); // Mon 9:30 ET
  segmentStart(t0 - 60000);
  onTradeTick('ES', 100, 5, t0 + 1000);
  onTradeTick('ES', 102, 5, t0 + 20000);
  onTradeTick('ES', 99, 10, t0 + 40000);
  onTradeTick('ES', 101, 5, t0 + 61000);
  let bars = mergedCandles('ES', t0 + 90000);
  const b0 = bars.find(b => b[0] === t0);
  check('tick-built 1m bar OHLCV', b0 && b0[1] === 100 && b0[2] === 102 &&
    b0[3] === 99 && b0[4] === 99 && b0[5] === 20, JSON.stringify(b0));
  // dxFeed backfill for a minute the relay never saw (restart gap)
  segmentEnd(t0 + 120000);
  onCandle('ES', { time: t0 + 180000, open: 103, high: 105, low: 102,
                   close: 104, volume: 50, vwap: 103.5 });
  segmentStart(t0 + 300000);
  bars = mergedCandles('ES', t0 + 360000);
  check('backfill fills gap minute', bars.some(b => b[0] === t0 + 180000 && b[2] === 105));
  const meta = candleMeta('ES', t0 + 360000);
  check('candleMeta records gap + tick/backfill counts',
    meta.gaps.length >= 1 && meta.tickMinutes >= 2 && meta.backfillMinutes >= 1 &&
    /Trade ticks/.test(meta.source), JSON.stringify(meta.gaps));
  segmentEnd(t0 + 360000);
}

(async () => {
  /* 1) mock feed */
  let { proc, out } = await run(18081, { MV_RELAY_MOCK: '1' });
  let health = await (await fetch('http://127.0.0.1:18081/health')).json();
  check('mock health feed=mock', health.feed === 'mock', JSON.stringify(health.contracts));
  const msgs = [];
  const ws = new WebSocket('ws://127.0.0.1:18081/ws',
    { headers: { Origin: 'https://fresh90211.github.io' } });
  ws.on('message', d => msgs.push(JSON.parse(d)));
  await sleep(2600);
  ws.close();
  const snap = msgs.find(m => m.type === 'snapshot');
  const ticks = msgs.filter(m => m.type === 'tick');
  check('snapshot on connect', !!snap && !!snap.instruments.ES.contract);
  check('tick pushes flowing', ticks.length >= 3, ticks.length + ' ticks');
  check('tick carries ES+NQ last/bid/ask',
    ticks.length > 0 && ticks[ticks.length - 1].updates.ES.last > 0 &&
    ticks[ticks.length - 1].updates.NQ.bid > 0);
  check('no secrets in log', !/client_secret|refresh_token/i.test(out()));
  const fpSnap = await (await fetch('http://127.0.0.1:18081/snapshot')).json();
  const fp = fpSnap.instruments.NQ.footprint;
  check('snapshot carries footprint block',
    !!fp && Array.isArray(fp.levels) && fp.levels.length === 41 &&
    !!fp.windows.m5 && !!fp.profile && Array.isArray(fp.absorption.active));
  check('mock prints classified (method volume > 0)',
    fp && (fp.methodVolume.quote + fp.methodVolume.tick) > 0,
    fp && JSON.stringify(fp.methodVolume));
  check('snapshot carries tick-built candles + candleMeta',
    Array.isArray(fpSnap.instruments.ES.candles1m) &&
    fpSnap.instruments.ES.candles1m.length > 0 &&
    !!fpSnap.instruments.ES.candleMeta &&
    /Trade ticks/.test(fpSnap.instruments.ES.candleMeta.source));
  check('tick payload carries current 1m bar + candleMeta',
    ticks.some(t => t.updates.ES && Array.isArray(t.updates.ES.candle1m) &&
      t.updates.ES.candleMeta));
  check('health carries candle coverage', !!health.candles &&
    health.candles.ES.tickMinutes >= 0 && 'gaps' in health.candles.ES,
    JSON.stringify(health.candles));
  check('tick payload carries footprint',
    ticks.some(t => t.updates.ES && t.updates.ES.footprint));
  check('snapshot carries absorptionLog array',
    Array.isArray(fpSnap.absorptionLog));
  const bfp = fpSnap.instruments.BTC && fpSnap.instruments.BTC.footprint;
  check('snapshot carries BTC footprint (mock prints, $25 buckets)',
    !!bfp && bfp.bucketPts === 25 && bfp.levels.length === 41 &&
    bfp.methodVolume.taker > 0 && /Kraken/.test(bfp.venue) &&
    bfp.venues && Object.keys(bfp.venues).length === 4,
    bfp && JSON.stringify(bfp.methodVolume));
  check('tick payload carries BTC footprint',
    ticks.some(t => t.updates.BTC && t.updates.BTC.footprint));
  check('health carries btcFeed status', health.btcFeed === 'mock',
    health.btcFeed);
  check('health carries per-venue BTC status',
    health.btcVenues && Object.keys(health.btcVenues).length === 4 &&
    Object.values(health.btcVenues).every(v => v.status === 'mock'),
    JSON.stringify(health.btcVenues));
  proc.kill();

  /* 2) no creds: relay serves, feed reports down, dashboard seed stands */
  ({ proc, out } = await run(18082, {
    MV_RELAY_MOCK: '', TASTYTRADE_CLIENT_ID: '',
    TASTYTRADE_CLIENT_SECRET: '', TASTYTRADE_REFRESH_TOKEN: '',
  }));
  await sleep(800);
  health = await (await fetch('http://127.0.0.1:18082/health')).json();
  check('no-creds health ok + feed down', health.ok && health.feed === 'down',
        health.feedDetail);
  const snap2 = await (await fetch('http://127.0.0.1:18082/snapshot')).json();
  check('no-creds snapshot served (null prices, nothing faked)',
        snap2.instruments.ES.last === null && snap2.feed.status === 'down');
  proc.kill();


  /* footprint evidence grading: synthetic lifecycle */
  const gt0 = 1700000000000;
  const g1 = gradeOnFlag({ product: 'NQ', trapped: 'buyers', level: 21486,
    lastPrice: 21486, window: 'm5', buyVol: 199, sellVol: 20, ts: gt0 });
  gradeOnTrade('NQ', 21492, gt0 + 60000);            // +6 adverse first
  gradeOnTrade('NQ', 21448, gt0 + 30 * 60000);       // -38 by +30m
  gradeOnTrade('NQ', 21450, gt0 + 60 * 60000);       // -36 by +60m
  check('grade buyers-trapped worked, MFE/MAE/horizons',
    g1.outcome === 'worked' && g1.mae === 6 && g1.mfe === 38 &&
    g1.moves.m30 === 38 && g1.moves.m60 === 36, JSON.stringify(g1));
  const g2 = gradeOnFlag({ product: 'BTC', trapped: 'sellers', level: 49800,
    lastPrice: 49810, window: 'm5', buyVol: 0.3, sellVol: 2.4,
    buyUsd: 14940, sellUsd: 119520, ts: gt0 });
  gradeOnTrade('BTC', 49640, gt0 + 120000);          // accepted through floor
  check('grade sellers-trapped accepted-through = failed',
    g2.outcome.startsWith('failed — accepted') && g2.invalidatedAtMs != null);
  const gs = gradeSummary();
  check('grade summary by instrument + suppressed counter',
    gs.NQ.worked >= 1 && gs.BTC.graded >= 1 &&
    typeof gradeSuppressed.NQ === 'number', JSON.stringify(gs));
  const { footprintGradesBlock } = require('./server.js');
  const gradesEp = footprintGradesBlock();
  check('footprint-grades endpoint shape (spawned relay)',
    !!gradesEp && gradesEp.shadow === true && gradesEp.vote === false &&
    Array.isArray(gradesEp.grades) && !!gradesEp.summary);
  console.log(failures ? failures + ' FAILURES' : 'ALL PASS');
  process.exit(failures ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
