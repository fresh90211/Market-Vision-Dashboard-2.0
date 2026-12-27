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
