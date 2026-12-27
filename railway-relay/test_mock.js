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
const { classifyTrade, Footprint } = require('./server.js');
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
  check('tick payload carries footprint',
    ticks.some(t => t.updates.ES && t.updates.ES.footprint));
  check('snapshot carries absorptionLog array',
    Array.isArray(fpSnap.absorptionLog));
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

  console.log(failures ? failures + ' FAILURES' : 'ALL PASS');
  process.exit(failures ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
