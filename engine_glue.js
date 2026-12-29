/* Market Vision in-page live engine glue (Fresh approved Dec 14, 2026).
 * Signals computed in the browser from live Hyperliquid proxy candles so a
 * stalled server push can never freeze the read. Server data.json seed still
 * supplies slow/keyed inputs only: Day Brief, catalysts/calendar, headlines,
 * Finnhub tape+volume (key never in page), Yahoo delayed anchor (display
 * only, zero vote), PnL/risk settings, MAG-7 news.
 * ES/NQ = Hyperliquid xyz index-perp proxies, NOT CME prints. Analysis only.
 */
(function (root) {
  "use strict";
  var HL = "https://api.hyperliquid.xyz/info";
  var MAG7 = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "QQQ"];
  var state = { prevEnv: null, prevInst: {}, dailyPrevClose: null, dailyAt: 0,
                liveAsOf: null, liveOk: false, lastError: null, running: false };

  function hl(body) {
    return fetch(HL, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body) }).then(function (r) {
        if (!r.ok) throw new Error("Hyperliquid HTTP " + r.status);
        return r.json();
      });
  }
  /* Candle cache + chunked backfill (Fresh Dec 16): a rate-limited/truncated
   * fetch must never erase history. Each tick merges whatever chunks land
   * into the cache; the next tick backfills the gap, and scanOrb's full
   * session rescan then catches the ORB confirmation up retroactively. */
  var candleCache = {};
  /* Pressure-chip trade tape: recentTrades is already pulled every live tick
   * for ES/NQ and on the BTC cadence. MAG-7 names rotate two-per-tick so
   * each xyz stock-perp tape refreshes about every 4 minutes without seven
   * unthrottled pulls. Merge into a rolling 75-minute cache (seeded from
   * data.json pressureTrades when present) so the 15-minute detectors have
   * coverage. A failed fetch keeps the cached tape; computePressure labels
   * it stale once it ages out. Display-only; never a signal vote. */
  var tradeCache = {};
  function mergeTrades(coin, raw, seedTrades, now) {
    var byKey = {};
    (tradeCache[coin] || []).concat(seedTrades || [], raw || []).forEach(function (t) {
      if (!t) return;
      var tr = { side: t.side, px: +(t.px != null ? t.px : t.price),
        sz: +(t.sz != null ? t.sz : t.size),
        time: +(t.time != null ? t.time : t.t),
        tid: t.tid != null ? t.tid : (t.hash || null) };
      if ((tr.side !== "B" && tr.side !== "A") || !isFinite(tr.px) ||
          !isFinite(tr.sz) || !(tr.sz > 0) || !isFinite(tr.time)) return;
      var key = tr.tid != null ? "tid:" + tr.tid
        : [tr.time, tr.side, tr.px, tr.sz].join("|");
      byKey[key] = tr;
    });
    var out = Object.keys(byKey).map(function (k) { return byKey[k]; })
      .filter(function (t) { return t.time >= now - 75 * 60000 && t.time <= now + 5000; })
      .sort(function (a, b) { return a.time - b.time; }).slice(-4000);
    tradeCache[coin] = out;
    return out;
  }
  /* Throttle (Fresh Dec 16): balance pull volume vs signal validity. ES/NQ
   * keep the 1-minute cadence and full session rescan, but once history is
   * cached each tick fetches only the last ~2 minutes and merges — the
   * engine sees identical candles, Hyperliquid sees ~1/100th the bytes.
   * MAG-7/BTC background pulls stagger to every 3rd minute (cache carries
   * between), macro dailies already cache 15 min. */
  function candles(coin, start, end) {
    var origStart = start; /* retain/filter against the ORIGINAL window:
     * the incremental fetch below narrows `start` to the last ~2 minutes,
     * and filtering the merged cache against that narrowed start truncated
     * history to ~62 minutes, erasing the 9:30-9:45 ORB window (NQ NO DATA
     * Dec 17, ES ORB misread Dec 18). Fix approved by Fresh Dec 18. */
    var cached = candleCache[coin] || [];
    if (cached.length && cached[0].t <= start + 3600000)
      start = Math.max(start, cached[cached.length - 1].t - 120000);
    var CHUNK = 6 * 3600000, reqs = [];
    for (var s0 = start; s0 < end; s0 += CHUNK)
      reqs.push(settle(hl({ type: "candleSnapshot", req: { coin: coin,
        interval: "1m", startTime: s0, endTime: Math.min(end, s0 + CHUNK) } })));
    return Promise.all(reqs).then(function (parts) {
      var byT = {};
      (candleCache[coin] || []).forEach(function (c) { byT[c.t] = c; });
      parts.forEach(function (raw) {
        (raw || []).forEach(function (c) {
          var cc = { t: c.t, o: +c.o, h: +c.h, l: +c.l, c: +c.c, v: +c.v || 0 };
          if (isFinite(cc.c)) byT[cc.t] = cc;
        });
      });
      var out = Object.keys(byT).map(function (k) { return byT[k]; })
        .filter(function (c) { return c.t >= origStart - 3600000 && c.t <= end; })
        .sort(function (a, b) { return a.t - b.t; });
      candleCache[coin] = out;
      if (!out.length) throw new Error("proxy candles empty " + coin);
      return out;
    });
  }
  function cachedCandles(coin, start, end) {
    var c = (candleCache[coin] || []).filter(function (x) {
      return x.t >= start - 3600000 && x.t <= end; });
    return c.length ? Promise.resolve(c) : candles(coin, start, end);
  }
  function settle(p) { return p.then(function (v) { return v; }, function () { return null; }); }

  function futFromSeed(i) {
    var lvl = {};
    (i.levels || []).forEach(function (l) { lvl[l.name] = l.price; });
    var daily = [];
    if (lvl["Prior day close"] != null) {
      daily = [{ t: (i.futuresAnchorAt || Date.now()) - 86400000,
        h: lvl["Prior day high"] != null ? lvl["Prior day high"] : lvl["Prior day close"],
        l: lvl["Prior day low"] != null ? lvl["Prior day low"] : lvl["Prior day close"],
        c: lvl["Prior day close"] }];
    }
    return { price: i.futuresAnchor != null ? i.futuresAnchor : null,
      changePct: i.dayChangePct != null ? i.dayChangePct : null,
      at: i.futuresAnchorAt != null ? i.futuresAnchorAt : null,
      prevClose: lvl["Prior day close"] != null ? lvl["Prior day close"] : null,
      daily: daily };
  }

  function tapeFromSeed(p) {
    var t = (p.cross && p.cross.tape) || {};
    var symbols = {}, anyVol = false;
    (t.quotes || []).forEach(function (q) {
      if (q.volume) { symbols[q.symbol] = q.volume; anyVol = true; }
    });
    return { ok: !!t.ok, fetchedAt: t.fetchedAt || null, quoteAt: t.quoteAt || null,
      quotes: t.quotes || [], error: t.error || null,
      volume: anyVol ? { updatedAt: t.fetchedAt || null, symbols: symbols } : null };
  }

  function dailyPrevClose(now, seedCache) {
    if (state.dailyPrevClose && now - state.dailyAt < 15 * 60000)
      return Promise.resolve(state.dailyPrevClose);
    if (seedCache && seedCache.dailyPrevClose && now - (seedCache.at || 0) < 15 * 60000) {
      state.dailyPrevClose = seedCache.dailyPrevClose; state.dailyAt = seedCache.at;
      return Promise.resolve(state.dailyPrevClose);
    }
    var syms = root.MVEngine.MACRO_SYMBOLS.concat(root.MVEngine.OVERNIGHT_SYMBOLS)
      .map(function (s) { return s.symbol; });
    var out = {};
    return Promise.all(syms.map(function (sym) {
      return settle(hl({ type: "candleSnapshot", req: { coin: "xyz:" + sym,
        interval: "1d", startTime: now - 6 * 86400000, endTime: now } }))
        .then(function (raw) {
          if (raw && raw.length >= 2) {
            var prev = Number(raw[raw.length - 2].c);
            if (isFinite(prev) && prev > 0) out[sym] = prev;
          }
        });
    })).then(function () {
      if (Object.keys(out).length) { state.dailyPrevClose = out; state.dailyAt = now; }
      return state.dailyPrevClose || (seedCache && seedCache.dailyPrevClose) || {};
    });
  }

  /* Compute a full live payload overlay from the server seed. Returns
   * {instruments, environment, session, sessionClock, mag7, agreement, asOf}
   * or throws (caller keeps seed render + stale banner logic). */
  function computeLive(seed) {
    var E = root.MVEngine, X = root.MVExtras, now = Date.now();
    var p = seed.payload, sess = E.sessionInfo(now);
    var orbOpen = E.etWallToMs(sess.orbDay.y, sess.orbDay.m, sess.orbDay.d, 9, 30);
    var start = Math.min(now - 42 * 3600000, orbOpen - 20 * 3600000);
    var sessStart = E.etWallToMs(sess.orbDay.y, sess.orbDay.m, sess.orbDay.d, 9, 25);
    var seedInst = {};
    p.instruments.forEach(function (i) { seedInst[i.symbol] = i; });
    var cache = (p.environment && p.environment.cache) || {};
    var magCoins = MAG7.map(function (s) { return s === "QQQ" ? "xyz:XYZ100" : "xyz:" + s; });
    state.tick = (state.tick || 0) + 1;
    var magDue = state.tick % 3 === 0, btcDue = state.tick % 3 === 1;
    var magTradeNames = MAG7.filter(function (s) { return s !== "QQQ"; });
    var magTradeStart = ((state.tick - 1) * 2) % magTradeNames.length;
    var magTradeDue = [magTradeNames[magTradeStart],
      magTradeNames[(magTradeStart + 1) % magTradeNames.length]];

    return Promise.all([
      candles("xyz:SP500", start, now), candles("xyz:XYZ100", start, now),
      settle(hl({ type: "allMids", dex: "xyz" })),
      settle(hl({ type: "recentTrades", coin: "xyz:SP500" })),
      settle(hl({ type: "recentTrades", coin: "xyz:XYZ100" })),
      dailyPrevClose(now, cache),
      Promise.all(magCoins.map(function (c) {
        return settle(magDue ? candles(c, sessStart, now) : cachedCandles(c, sessStart, now));
      })),
      settle(btcDue ? candles("BTC", now - 42 * 3600000, now)
                    : cachedCandles("BTC", now - 42 * 3600000, now)),
      settle(btcDue || !state.ctxs ? hl({ type: "metaAndAssetCtxs" })
                                   : Promise.resolve(state.ctxs)),
      settle(btcDue ? hl({ type: "recentTrades", coin: "BTC" })
                    : Promise.resolve(state.btcTrades || null)),
      settle(btcDue ? candles("xyz:GOLD", now - 42 * 3600000, now)
                    : cachedCandles("xyz:GOLD", now - 42 * 3600000, now)),
      settle(btcDue || !state.fng
        ? fetch("https://api.alternative.me/fng/?limit=1").then(function (r) { return r.json(); })
        : Promise.resolve(state.fng)),
      Promise.all(magTradeDue.map(function (sym) {
        return settle(hl({ type: "recentTrades", coin: "xyz:" + sym }));
      }))
    ]).then(function (res) {
      var esC = res[0], nqC = res[1], mids = res[2], daily = res[5], magCandles = res[6];
      if (!esC.length || !nqC.length) throw new Error("proxy candles empty");
      /* Core pressure vote keeps its original fresh-print window; only the
       * display-only chip detectors read the merged rolling tape. */
      var freshTrades = [res[3], res[4]].map(function (raw) {
        return raw ? raw.map(function (t) {
          return { side: t.side, px: +t.px, sz: +t.sz, time: t.time };
        }).filter(function (t) { return isFinite(t.px) && isFinite(t.sz); }) : null;
      });
      var trades = [
        mergeTrades("xyz:SP500", res[3],
          (seedInst.ES || {}).pressureTrades, now),
        mergeTrades("xyz:XYZ100", res[4],
          (seedInst.NQ || {}).pressureTrades, now)];
      var risk = Object.assign({}, seed.pnl.risk || {}, {
        settings: seed.pnl.settings, realized: seed.pnl.realized,
        remaining: seed.pnl.remaining });
      var mk = function (symbol, coin, cnd, tr) {
        var prev = state.prevInst[symbol] || seedInst[symbol] || {};
        return E.computeInstrument({ symbol: symbol, coin: coin, candles: cnd,
          fut: futFromSeed(seedInst[symbol] || {}), sess: sess, now: now, risk: risk,
          prevRegime: prev.regime || null,
          prevRegimeChangedAt: prev.regimeChangedAt || null, trades: tr });
      };
      var instruments = [mk("ES", "xyz:SP500", esC, freshTrades[0]),
                         mk("NQ", "xyz:XYZ100", nqC, freshTrades[1])];
      /* Exact-CME ORB/regime/VWAP/range/flow/tape overlay BEFORE the
       * environment build so its votes/gates read exact inputs when
       * fresh (proxy fallback labeled). Signal/grade untouched. */
      instruments.forEach(function (i) {
        var seedExact = (seedInst[i.symbol] || {}).exactCme;
        if (seedExact) i.exactCme = seedExact;
        try { X.applyExactOrbEnv(i, now); } catch (e) { /* proxy stands */ }
      });
      var es = instruments[0], nq = instruments[1];
      var agreement = es.regime === nq.regime
        ? "ES and NQ agree — both " + es.regime
        : (es.regimeScore > 20 && nq.regimeScore < -20) ||
          (es.regimeScore < -20 && nq.regimeScore > 20)
          ? "⚠ ES/NQ divergence — ES " + es.regime + " (" + es.regimeScore + ") vs NQ " +
            nq.regime + " (" + nq.regimeScore + "); downgrade conviction"
          : "ES " + es.regime + " (" + es.regimeScore + ") · NQ " + nq.regime +
            " (" + nq.regimeScore + ") — no hard conflict";
      var env = E.buildEnvironment({ now: now, sess: sess, mids: mids,
        dailyPrevClose: daily, prevEnv: state.prevEnv || p.environment,
        mag7: p.cross.mag7, tape: tapeFromSeed(p), instruments: instruments,
        calendarEvents: cache.calendarEvents || [], calendarOk: !!cache.calendarOk,
        headlines: cache.headlines || [], headlinesOk: !!cache.headlinesOk,
        cacheAt: cache.at || now });
      /* Provenance labels: exact-CME components vs external/proxy. */
      (env.reads || []).forEach(function (r) {
        var m = /^(orb|vwap|pressure|range|volume)-(ES|NQ)$/.exec(r.id || "");
        if (m) {
          var inst = instruments[m[2] === "ES" ? 0 : 1];
          if (inst.envSource === "exact-cme") {
            r.source = "exact CME (tastytrade DXLink candles/tape)";
            r.title = r.title.replace(" (proxy trade stream)", " (exact CME tape)")
              + " · exact CME";
            if (m[1] === "pressure")
              r.effect = "Gate: divergence against the signal direction caps grade at B and halves size. Exact CME tape delta (quote-rule inferred aggressor, 45s window).";
          } else {
            r.source = "Hyperliquid xyz proxy (exact CME stale/absent)";
          }
        } else if (r.id === "agreement") {
          r.source = instruments.every(function (i) {
            return i.regimeScoreSource === "exact-cme";
          }) ? "exact CME regime scores" : "proxy regime scores";
        }
      });
      env.exactComponents = instruments.map(function (i) {
        return { symbol: i.symbol, source: i.envSource || "proxy",
                 exactAgeMs: i.envExactAgeMs != null ? i.envExactAgeMs : null };
      });
      instruments.forEach(function (i) { E.applyEnvironment(i, env, sess.cmeOpen); });

      /* Builder extras: bounce/zones/VWAP-EMA refresh, sizing/entry, clock, MAG-7.
       * Work on a shallow payload clone so seed slow fields stay intact. */
      var live = { build: seed.build, pnl: seed.pnl,
        payload: Object.assign({}, p, { instruments: instruments, environment: env }) };
      var sessCandles = { ES: esC.filter(function (c) { return c.t >= sessStart; }),
                          NQ: nqC.filter(function (c) { return c.t >= sessStart; }) };
      instruments.forEach(function (i) {
        var dec = i.symbol === "ES" ? 1 : 0;
        i.proxyCoin = i.symbol === "ES" ? "xyz:SP500" : "xyz:XYZ100";
        i.priceSource = "Hyperliquid xyz proxy (live, in-page engine)";
        /* chart arrays in the page's [t,o,h,l,c] shape */
        var c1 = sessCandles[i.symbol].slice(-90);
        i.candles1m = c1.map(function (c) { return [c.t, c.o, c.h, c.l, c.c, c.v || 0]; });
        i.candles5m = X.agg5(sessCandles[i.symbol]).slice(-72)
          .map(function (c) { return [c.t, round2(c.o), round2(c.h), round2(c.l), round2(c.c), c.v || 0]; });
        /* Display-only pressure chips: structured events for the card row
         * and journal/report-card grading. No vote/grade/size effect. */
        /* Exact CME snapshot (incl. tape) must be attached BEFORE the
         * pressure detectors run so fresh exact tape can drive the
         * display chips; stale/absent tape falls back to proxy. */
        var seedExact = (seedInst[i.symbol] || {}).exactCme;
        if (seedExact) i.exactCme = seedExact;
        i.pressureTrades = trades[i.symbol === "ES" ? 0 : 1];
        i._pressureCandles = (i.symbol === "ES" ? esC : nqC).slice(-180);
        try { i.pressureChips = X.computePressure(i, now); }
        catch (e) { i.pressureChips = { status: "unavailable", events: [],
          reason: "pressure unavailable — detector error", method: "proxy" }; }
        var closes = c1.map(function (c) { return c.c; });
        i.emaSeries9 = emaSeries(closes, 9); i.emaSeries21 = emaSeries(closes, 21);
        i.bounce = (state.prevInst[i.symbol] || seedInst[i.symbol] || {}).bounce;
        try { X.recomputeBounce(i, sessCandles[i.symbol], now); } catch (e) { /* keep seed bounce */ }
        /* futures estimate: server seed is Tradier-anchored (live SPY/QQQ ×
         * futures/ETF ratio); in-page we only carry it forward by the proxy
         * move since the seed print, re-anchored every server build. Stale
         * Tradier print (>5m in RTH) neutralizes to rough-zone labeling. */
        var si = seedInst[i.symbol] || {};
        /* Exact CME snapshot rides from the seed untouched: the in-page
         * proxy engine must never overwrite the exact headline. Render
         * ages it out (fresh <=7m) and falls back to labeled proxy. */
        if (si.exactCme) i.exactCme = si.exactCme;
        ["futuresAnchor", "futuresAnchorAt", "futuresEstimate", "futuresShift",
         "futuresUncertainty", "futuresEstimateNote", "basis", "anchorMethod",
         "anchorSource", "anchorEtf", "anchorEtfPrice", "anchorEtfAt",
         "anchorRatio", "anchorCorrectionPts", "basisEstimate",
         "anchorProxyPrice", "driftCheckAt",
         "driftCheckCorrectionPts"].forEach(function (k) {
          if (si[k] != null) i[k] = si[k];
        });
        if (si.anchorMethod === "tastytrade-exact" && si.futuresEstimate != null) {
          /* Exact print is a fixed anchor, not carried by proxy drift.
           * Shift stays at the seed basis; render labels exact age and
           * neutralizes once stale. */
          i.futuresEstimate = si.futuresEstimate;
          i.futuresShift = si.futuresShift;
          i.basisEstimate = si.futuresShift;
        } else if (si.futuresEstimate != null && si.anchorProxyPrice != null && i.price != null) {
          i.futuresEstimate = roundDec(si.futuresEstimate + (i.price - si.anchorProxyPrice), dec);
          i.futuresShift = roundDec(i.futuresEstimate - i.price, dec);
          i.basisEstimate = i.futuresShift;
          var etfAgeMin = si.anchorEtfAt ? (now - si.anchorEtfAt) / 60000 : null;
          if (si.anchorMethod === "tradier" && sess.rth && etfAgeMin != null && etfAgeMin > 5) {
            i.futuresUncertainty = "±10+ pts — Tradier anchor stale, neutralized; rough zone only";
            i.futuresEstimateNote = "Tradier anchor stale — estimate carried by proxy move only; not a CME print";
          }
        } else if (si.futuresAnchor != null && si.futuresAnchorAt) {
          var past = sessCandles[i.symbol].filter(function (c) { return c.t <= si.futuresAnchorAt; });
          if (past.length && i.price != null) {
            i.futuresEstimate = roundDec(si.futuresAnchor + (i.price - past[past.length - 1].c), dec);
            i.futuresShift = roundDec(i.futuresEstimate - i.price, dec);
            var ageMin = (now - si.futuresAnchorAt) / 60000;
            i.futuresUncertainty = ageMin <= 15 ? "±a few pts"
              : "±10+ pts — anchor stale, treat as rough zone only";
            i.futuresEstimateNote = "delayed anchor + proxy move since anchor time; basis assumed constant — estimate, not a CME print";
          }
        }
      });
      var anchors = {};
      instruments.forEach(function (i) {
        var si = seedInst[i.symbol] || {};
        if (si.futuresAnchor != null) anchors[i.symbol] = {
          price: si.futuresAnchor, at: si.futuresAnchorAt,
          estimate: si.futuresEstimate, proxyPrice: si.anchorProxyPrice,
          method: si.anchorMethod, note: si.futuresEstimateNote,
          uncertainty: si.futuresUncertainty };
      });
      /* Exact CME zones/levels/invalidation/target/entry-zones overlay
       * (fresh exact only; stale falls back to labeled proxy levels). */
      instruments.forEach(function (i) {
        try { X.applyExactLevels(i, now); } catch (e) { /* proxy levels stand */ }
        /* Shadow exact signal (display/archive only, ungraded): read
         * vs live proxy signal; never feeds signal/grade/sizing. */
        try { i.exactShadow = X.exactShadowRead(i, now); }
        catch (e) { i.exactShadow = null; }
        /* Approaching-area warnings + Key Level Watch (display-only). */
        try { i.areaWarnings = X.exactAreaWarnings(i, now); }
        catch (e) { i.areaWarnings = null; }
        try { i.keyLevels = X.exactKeyLevels(i, now); }
        catch (e) { i.keyLevels = null; }
      });
      try { X.recomputeDerived(live, now, anchors); } catch (e) { /* sizing from core stands */ }
      try { X.buildSessionClock(live, now); } catch (e) { live.payload.sessionClock = p.sessionClock; }
      var quotes = ((p.cross.tape || {}).quotes || []).filter(function (q) {
        return MAG7.indexOf(q.symbol) >= 0;
      });
      var bySym = {};
      MAG7.forEach(function (s, ix) { if (magCandles[ix]) bySym[s] = magCandles[ix]; });
      var seedMag = {};
      (((p.mag7 || {}).names) || []).forEach(function (n) { seedMag[n.symbol] = n; });
      var magRawTrades = {};
      magTradeDue.forEach(function (sym, ix) { magRawTrades[sym] = res[12][ix]; });
      var pressureTradesBySymbol = {};
      MAG7.forEach(function (sym) {
        var coin = sym === "QQQ" ? "xyz:XYZ100" : "xyz:" + sym;
        var raw = sym === "QQQ" ? res[4] : (magRawTrades[sym] || null);
        pressureTradesBySymbol[sym] = mergeTrades(coin, raw,
          (seedMag[sym] || {}).pressureTrades, now);
      });
      var mag7 = p.mag7;
      try {
        X.buildMag7(live, quotes, now, { candlesBySymbol: bySym,
          pressureTradesBySymbol: pressureTradesBySymbol });
        mag7 = live.payload.mag7;
        var seedNews = {};
        ((p.mag7 || {}).names || []).forEach(function (n) { seedNews[n.symbol] = n.news; });
        (mag7.names || []).forEach(function (n) {
          if ((!n.news || !n.news.length) && seedNews[n.symbol]) n.news = seedNews[n.symbol];
        });
      } catch (e) { /* keep seed MAG-7 */ }

      if (res[8]) state.ctxs = res[8];
      if (res[9]) state.btcTrades = res[9];
      if (res[11]) state.fng = res[11];
      var goldOut = null;
      try { goldOut = computeGold(res[10], risk, now); } catch (e) { goldOut = null; }
      var btcOut = null;
      try { btcOut = computeBtc(seed, res[7], res[8], res[9], res[11], env, risk, now); }
      catch (e) { btcOut = null; }
      state.prevEnv = env;
      instruments.forEach(function (i) { state.prevInst[i.symbol] = i; });
      state.liveAsOf = now; state.liveOk = true; state.lastError = null;
      return { instruments: instruments, environment: env,
        session: { phase: sess.phase, cmeOpen: sess.cmeOpen, rth: sess.rth,
          silverBullet: sess.silverBullet, nextWindow: sess.nextWindow,
          etClock: new Date(now).toLocaleTimeString("en-US",
            { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" }) + " ET" },
        sessionClock: live.payload.sessionClock, mag7: mag7,
        btc: btcOut, gold: goldOut, agreement: agreement, asOf: now };
    });
  }

  /* ---------- BTC mode (Fresh Dec 14, 6:08 PM ET) ----------
   * Same AND-gate engine (MVEngine.computeInstrument) on live Hyperliquid
   * BTC perp candles — real BTC, 24/7, NO ORB (no open/close): ORB trigger/
   * target/reasons are stripped so the opening range cannot drive the read.
   * BTC environment composite = individual votes (trend, VWAP, funding/OI/
   * premium, ETH/SOL breadth, SPY/QQQ risk, DXY/gold/oil/VIX macro, Fear &
   * Greed, news sentiment, mean-reversion stack, Fib 0.618, Kalshi lens)
   * fed through the same applyEnvironment gates. Sizing in dollars of
   * exposure / $ move — never micros. Companion seed (news/Fib/Kalshi/
   * levels/technicals/macro) comes from data.json payload.btcSeed, age-labeled;
   * stale seed votes drop neutral. Analysis only. */
  function clamp1(x) { return Math.max(-1, Math.min(1, x)); }
  function voteOf(score, weight) {
    return score >= weight * 0.25 ? "bullish" : score <= -weight * 0.25 ? "bearish" : "neutral";
  }
  function cryptoClock(now) {
    var p = root.MVEngine.etParts(now), mins = p.H * 60 + p.M;
    var wins = [
      { phase: "ASIA SESSION", window: "7:00 PM–3:00 AM", start: 19 * 60, end: 27 * 60,
        detail: "Asia hours — thinner BTC liquidity, moves can exaggerate; demand a level + trigger, smaller $ risk." },
      { phase: "LONDON SESSION", window: "3:00–11:30 AM", start: 3 * 60, end: 11 * 60 + 30,
        detail: "London hours — volume builds, first real directional push of the day often forms here." },
      { phase: "NEW YORK SESSION", window: "8:00 AM–5:00 PM", start: 8 * 60, end: 17 * 60,
        detail: "New York hours — deepest liquidity, equity correlation highest; macro releases hit BTC here." },
      { phase: "NY CLOSE / EVENING", window: "5:00–7:00 PM", start: 17 * 60, end: 19 * 60,
        detail: "Post-equity-close drift — positioning for Asia, watch funding and weekend gap risk." }
    ];
    var cur = null;
    wins.forEach(function (w) {
      var m = mins < 3 * 60 ? mins + 1440 : mins;
      if (m >= w.start && m < w.end && !cur) cur = w;
    });
    if (!cur) cur = wins[0];
    var order = ["LONDON SESSION", "NEW YORK SESSION", "NY CLOSE / EVENING", "ASIA SESSION"];
    var next = wins.filter(function (w) {
      return w.phase === order[(order.indexOf(cur.phase) + 1) % order.length];
    })[0];
    return { phase: cur.phase, window: cur.window, detail: cur.detail,
      next: next ? { phase: next.phase, window: next.window } : null,
      windows: wins.map(function (w) {
        return { phase: w.phase, window: w.window, active: w.phase === cur.phase };
      }),
      note: "BTC trades 24/7 — no open, no close, no ORB. Sessions are liquidity windows, not gates." };
  }
  function buildBtcEnv(btc, ctx, fng, seed, liveEnv, now) {
    var p = seed.payload, bs = p.btcSeed || null;
    var seedAgeH = bs && bs.asOf ? (now - bs.asOf) / 3600000 : null;
    var seedStale = seedAgeH === null || seedAgeH > 6;
    var reads = [];
    function add(r) {
      r.vote = r.vote || voteOf(r.score, r.weight);
      r.effect = r.effect || ("Votes " + (r.score >= 0 ? "+" : "") + r.score + "/" +
        r.weight + " into the BTC environment composite; hostile composite (≤-35) " +
        "caps counter-environment longs at Grade B and halves $ risk (same gates as ES/NQ).");
      reads.push(r);
    }
    var px = btc.price;
    add({ id: "btc-regime", group: "BTC trend & structure", title: "BTC regime (EMA/structure/VWAP engine)",
      reading: btc.regime + " (" + btc.regimeScore + ") · " + btc.structure + " · " + btc.vwapSide,
      meaning: btc.regimeScore >= 45 ? "Trend up — longs have the wind, shorts are countertrend scalps only."
        : btc.regimeScore <= -45 ? "Trend down — shorts have the wind, longs are countertrend bounce scalps only."
        : "No dominant trend — level-to-level scalps, smaller $ risk.",
      action: "Trade with the regime; countertrend only via the bounce/dip layer at reduced $ risk.",
      weight: 20, score: Math.round(clamp1(btc.regimeScore / 100) * 20),
      source: "live Hyperliquid BTC perp candles, in-page engine", stale: false });
    var z = btc.vwapBands && btc.vwapBands.z;
    add({ id: "btc-vwap", group: "BTC trend & structure", title: "VWAP position / stretch",
      reading: "VWAP " + (btc.vwap != null ? Math.round(btc.vwap) : "—") + " · " +
        (z != null ? (z >= 0 ? "+" : "") + z + "σ" : "z —"),
      meaning: z != null && Math.abs(z) >= 2 ? "Stretched ≥2σ from VWAP — chasing is penalized by the gate (grade cap + halved $ risk); pullback entries only."
        : z != null && z > 0 ? "Above VWAP — intraday buyers in control, dips toward VWAP are the long location."
        : "Below VWAP — intraday sellers in control, rallies toward VWAP are the short location.",
      action: "Use VWAP as the pullback level, not a chase trigger.",
      weight: 10, score: z == null ? 0 : Math.round(clamp1(z / 2) * 10),
      source: "live BTC candles (ET-day VWAP)", stale: false });
    var funding = ctx && isFinite(+ctx.funding) ? +ctx.funding : null;
    var fPct = funding === null ? null : funding * 100;
    add({ id: "btc-funding", group: "Derivatives positioning", title: "Perp funding (Hyperliquid, hourly)",
      reading: fPct === null ? "funding unavailable" : (fPct >= 0 ? "+" : "") + fPct.toFixed(4) + "%/h" +
        (Math.abs(fPct) >= 0.01 ? " — crowded" : " — near neutral"),
      meaning: fPct === null ? "No funding read — vote neutral, nothing estimated."
        : fPct >= 0.01 ? "Longs paying up — crowded long, squeeze-down fuel; contrarian bearish vote."
        : fPct <= -0.01 ? "Shorts paying up — crowded short, squeeze-up fuel; contrarian bullish vote."
        : "Funding near zero — positioning not stretched either way.",
      action: "Crowded side gets smaller $ risk; funding flips are a warning, not a trigger.",
      weight: 10, score: fPct === null ? 0 : Math.round(clamp1(-fPct / 0.01) * 10),
      source: "Hyperliquid metaAndAssetCtxs (live)", stale: false });
    var oi = ctx && isFinite(+ctx.openInterest) ? +ctx.openInterest : null;
    var oiScore = 0, oiReading = "OI baseline initializing — vote neutral until snapshots accumulate";
    if (oi !== null && state.prevOi && state.prevOiPx) {
      var dOi = (oi - state.prevOi) / state.prevOi * 100;
      var dPx = (px - state.prevOiPx) / state.prevOiPx * 100;
      oiReading = "OI " + Math.round(oi).toLocaleString("en-US") + " BTC (" +
        (dOi >= 0 ? "+" : "") + dOi.toFixed(2) + "% since last snapshot) · price " +
        (dPx >= 0 ? "+" : "") + dPx.toFixed(2) + "%";
      oiScore = Math.abs(dOi) < 0.05 ? 0
        : Math.round(clamp1((dPx >= 0 ? 1 : -1) * (dOi > 0 ? 1 : 0.4) * Math.min(1, Math.abs(dOi) / 0.5)) * 5);
    }
    if (oi !== null) { state.prevOi = oi; state.prevOiPx = px; }
    add({ id: "btc-oi", group: "Derivatives positioning", title: "Open interest vs price",
      reading: oiReading,
      meaning: "Rising OI with price = fresh money behind the move; rising OI against price = fresh counter-positioning (squeeze fuel).",
      action: "Confirmation vote only — never a standalone trigger.",
      weight: 5, score: oiScore, source: "Hyperliquid metaAndAssetCtxs (live)", stale: false });
    var prem = ctx && isFinite(+ctx.premium) ? +ctx.premium * 100 : null;
    add({ id: "btc-premium", group: "Derivatives positioning", title: "Perp premium vs oracle",
      reading: prem === null ? "premium unavailable" : (prem >= 0 ? "+" : "") + prem.toFixed(3) + "%",
      meaning: prem === null ? "No premium read — vote neutral."
        : prem > 0.03 ? "Perp bid over oracle — aggressive long demand."
        : prem < -0.03 ? "Perp offered under oracle — aggressive short demand / spot-led selling."
        : "Perp in line with oracle — no positioning extreme.",
      action: "Extreme premium = crowded side, trim $ risk chasing that direction.",
      weight: 5, score: prem === null ? 0 : Math.round(clamp1(prem / 0.05) * 5),
      source: "Hyperliquid metaAndAssetCtxs (live)", stale: false });
    var alts = (state.btcAlts || []).filter(function (a) { return a.changePct != null; });
    var altAvg = alts.length ? alts.reduce(function (s, a) { return s + a.changePct; }, 0) / alts.length : null;
    add({ id: "btc-alts", group: "Correlated assets & macro", title: "ETH / SOL breadth (crypto beta)",
      reading: alts.length ? alts.map(function (a) {
          return a.symbol + " " + (a.changePct >= 0 ? "+" : "") + a.changePct.toFixed(2) + "% vs prior day";
        }).join(" · ") : "ETH/SOL unavailable",
      meaning: altAvg === null ? "No alt read — vote neutral."
        : altAvg >= 1 ? "Alts bid with BTC — broad crypto risk-on, long scalps have sponsorship."
        : altAvg <= -1 ? "Alts offered with BTC — broad crypto risk-off, rallies lack sponsorship."
        : "Alts mixed — BTC move is idiosyncratic, demand a cleaner level.",
      action: "BTC longs into red alts need Grade A structure; same in reverse for shorts.",
      weight: 10, score: altAvg === null ? 0 : Math.round(clamp1(altAvg / 3) * 10),
      source: "Hyperliquid ETH/SOL perp vs prior-day price (live)", stale: false });
    var tape = (p.cross && p.cross.tape) || {};
    var spyQ = (tape.quotes || []).filter(function (q) { return q.symbol === "SPY" || q.symbol === "QQQ"; });
    var tapeAgeH = tape.fetchedAt ? (now - tape.fetchedAt) / 3600000 : null;
    var riskAvg = spyQ.length ? spyQ.reduce(function (s, q) { return s + (q.changePct || 0); }, 0) / spyQ.length : null;
    var riskStale = riskAvg === null || tapeAgeH === null || tapeAgeH > 12;
    add({ id: "btc-risk", group: "Correlated assets & macro", title: "Equity risk tape (SPY/QQQ)",
      reading: spyQ.length ? spyQ.map(function (q) {
          return q.symbol + " " + (q.changePct >= 0 ? "+" : "") + (+q.changePct).toFixed(2) + "%";
        }).join(" · ") + (tapeAgeH !== null ? " · tape " + tapeAgeH.toFixed(1) + "h old" : "")
        : "SPY/QQQ tape unavailable in seed",
      meaning: riskStale ? "Tape stale/unavailable — vote neutral, delayed data never votes."
        : riskAvg >= 0.3 ? "Equities bid — BTC long scalps have macro sponsorship (BTC–SPY correlation is real in risk-off tapes)."
        : riskAvg <= -0.3 ? "Equities offered — BTC longs fight the tape; shorts aligned."
        : "Equities flat — BTC trades on its own flow.",
      action: "Outside equity hours this is last-session context only, labeled by age.",
      weight: 10, score: riskStale ? 0 : Math.round(clamp1(riskAvg / 1) * 10),
      source: "Finnhub real-time tape via server seed", stale: riskStale });
    var macro = (bs && bs.macro) || [];
    function mOf(k) { var m = macro.filter(function (x) { return x.key === k; })[0]; return m ? m.move1d : null; }
    var dxy = mOf("DXY"), gld = mOf("GLD"), uso = mOf("USO"), vix = mOf("VIX");
    var macroScore = 0, macroParts = [];
    [["DXY", dxy, -1, 0.3], ["Gold", gld, 1, 0.8], ["Oil", uso, -0.5, 1.5], ["VIX", vix, -1, 4]]
      .forEach(function (t) {
        if (t[1] === null || t[1] === undefined) return;
        macroParts.push(t[0] + " " + (t[1] >= 0 ? "+" : "") + (+t[1]).toFixed(2) + "%");
        macroScore += clamp1(t[1] / t[3]) * t[2];
      });
    add({ id: "btc-macro", group: "Correlated assets & macro", title: "Dollar / gold / oil / VIX (companion macro)",
      reading: macroParts.length ? macroParts.join(" · ") +
          (seedAgeH !== null ? " · seed " + seedAgeH.toFixed(1) + "h old" : "")
        : "companion macro unavailable in seed",
      meaning: seedStale ? "Companion seed stale (>6h) — vote neutral until the next seed refresh."
        : macroScore >= 1 ? "Macro tailwind: dollar soft / gold bid / vol calm supports BTC longs."
        : macroScore <= -1 ? "Macro headwind: dollar bid / vol up is the classic BTC long headwind stack."
        : "Macro cross-currents cancel — chart gates decide.",
      action: "Headwind stack caps counter-macro size via the composite gate.",
      weight: 10, score: seedStale || !macroParts.length ? 0 : Math.round(clamp1(macroScore / 2) * 10),
      source: "BTC Companion macro correlations (server seed)", stale: seedStale });
    var fgVal = fng && fng.data && fng.data[0] ? +fng.data[0].value : null;
    var fgLabel = fng && fng.data && fng.data[0] ? fng.data[0].value_classification : null;
    add({ id: "btc-fng", group: "Sentiment & companion stack", title: "Crypto Fear & Greed",
      reading: fgVal === null || !isFinite(fgVal) ? "Fear & Greed unavailable"
        : fgVal + " — " + fgLabel + " (daily index)",
      meaning: fgVal === null || !isFinite(fgVal) ? "No sentiment read — vote neutral."
        : fgVal <= 20 ? "Extreme fear — hostile environment for trend longs, but historically bounce fuel at demand; vote reads bearish, bounce layer reads opportunity."
        : fgVal >= 80 ? "Extreme greed — euphoric tape, long chasing is late; dip layer arms on weakness."
        : "Sentiment mid-range — no contrarian extreme.",
      action: "Sentiment never triggers alone; it sizes conviction at levels.",
      weight: 10, score: fgVal === null || !isFinite(fgVal) ? 0 : Math.round(clamp1((fgVal - 50) / 50) * 10),
      source: "alternative.me Fear & Greed (live fetch, daily index)", stale: false });
    var nc = (bs && bs.newsCounts) || null;
    var newsScore = 0;
    if (nc && !seedStale) {
      var tot = Math.max(1, (nc.positive || 0) + (nc.negative || 0) + (nc.neutral || 0));
      newsScore = Math.round(clamp1(((nc.positive || 0) - (nc.negative || 0)) / tot * 3) * 5);
    }
    add({ id: "btc-news", group: "Sentiment & companion stack", title: "BTC news sentiment (companion feed)",
      reading: nc ? (nc.positive || 0) + " positive / " + (nc.negative || 0) + " negative / " +
          (nc.neutral || 0) + " neutral · " + (nc.impact3 || 0) + " high-impact" +
          (seedAgeH !== null ? " · seed " + seedAgeH.toFixed(1) + "h old" : "")
        : "news counts unavailable in seed",
      meaning: seedStale ? "News seed stale (>6h) — vote neutral; headlines below are age-labeled."
        : newsScore > 0 ? "Headline flow net positive — dip-buying sponsorship."
        : newsScore < 0 ? "Headline flow net negative — rallies meet supply until flow turns."
        : "Headline flow balanced — no news edge either way.",
      action: "High-impact negative cluster + breakdown = stand down longs until structure reclaims.",
      weight: 5, score: newsScore, source: "BTC Companion RSS sentiment (server seed)", stale: seedStale });
    var tech = (bs && bs.technicals) || null;
    var mrScore = 0, mrReading = "technicals unavailable in seed";
    if (tech) {
      mrReading = "RSI14 " + (tech.rsi14 != null ? Math.round(tech.rsi14) : "—") +
        " · z20 " + (tech.z20 != null ? (+tech.z20).toFixed(2) : "—") +
        " · vs 20d VWAP " + (tech.vwapDistancePct != null ? (+tech.vwapDistancePct).toFixed(1) + "%" : "—") +
        (seedAgeH !== null ? " · seed " + seedAgeH.toFixed(1) + "h old" : "");
      if (!seedStale) {
        var rsiPart = tech.rsi14 == null ? 0 : clamp1((50 - tech.rsi14) / 25);
        var zPart = tech.z20 == null ? 0 : clamp1(-tech.z20 / 1.5);
        mrScore = Math.round(clamp1((rsiPart + zPart) / 2) * 10);
      }
    }
    add({ id: "btc-meanrev", group: "Sentiment & companion stack", title: "Mean-reversion stack (RSI / z-score / VWAP stretch)",
      reading: mrReading,
      meaning: seedStale ? "Technicals seed stale (>6h) — vote neutral."
        : mrScore >= 4 ? "Oversold/stretched down — contrarian bounce fuel at demand; this vote fights the trend on purpose, size it small."
        : mrScore <= -4 ? "Overbought/stretched up — contrarian dip fuel at supply; chasing longs is late."
        : "No stretch extreme — mean-reversion layer quiet.",
      action: "Stretch + level + trigger = countertrend scalp; stretch alone = nothing.",
      weight: 10, score: mrScore, source: "BTC Companion technicals (server seed)", stale: seedStale });
    var fib = (bs && bs.bounceFib) || null;
    var fibScore = 0, fibReading = "no active bounce Fib in seed";
    if (fib && fib.active) {
      var above = px !== null && fib.confirmationLine != null && px >= fib.confirmationLine;
      fibReading = "drop $" + Math.round(fib.low) + "–$" + Math.round(fib.high) +
        " · 0.618 confirmation $" + Math.round(fib.confirmationLine) +
        " · status " + fib.status + (above ? " · price above confirmation" : " · price below confirmation");
      fibScore = seedStale ? 0 : above ? 5 : fib.status === "confirmed" ? 3 : -2;
    }
    add({ id: "btc-fib", group: "Sentiment & companion stack", title: "Bounce Fib 0.618 confirmation (Fresh template)",
      reading: fibReading,
      meaning: !fib || !fib.active ? "No drop template active — vote neutral."
        : seedStale ? "Fib seed stale (>6h) — vote neutral; levels below age-labeled."
        : fibScore > 0 ? "Two full-body candles above 0.618 = bounce confirmed on Fresh's template — long scalps get permission toward pre-drop high."
        : "Below 0.618 — bounce unconfirmed; longs are anticipation, not confirmation.",
      action: "Confirmation line is the line in the sand; double rejection there voids the bounce read.",
      weight: 5, score: fibScore, source: "BTC Companion bounce Fib (server seed)", stale: seedStale });
    var kal = ((bs && bs.kalshi) || []).filter(function (k) {
      return k.series === "KXBTC15M" && Date.parse(k.closeTime) > now;
    })[0] || null;
    add({ id: "btc-kalshi", group: "Sentiment & companion stack", title: "Kalshi hourly/15m lens",
      reading: kal ? kal.title + " strike $" + Math.round(kal.strike) + " · market " +
          Math.round(kal.mid * 100) + "¢ YES · model " + Math.round(kal.modelP * 100) +
          "% · " + kal.tier : "no live Kalshi BTC contract in seed (expired or unavailable)",
      meaning: !kal ? "Kalshi lens expired/unavailable — vote neutral, nothing substituted."
        : kal.mid >= 0.55 ? "Prediction market leaning up near-term — mild sponsorship for long scalps."
        : kal.mid <= 0.45 ? "Prediction market leaning down near-term — mild headwind for longs."
        : "Prediction market coin-flip — no lens edge.",
      action: "Lens only — never a trigger, never a trade instruction.",
      weight: 5, score: kal ? Math.round(clamp1((kal.mid - 0.5) * 4) * 5) : 0,
      source: "BTC Companion Kalshi scan (server seed)", stale: !kal });
    var totalW = reads.reduce(function (s, r) { return s + r.weight; }, 0);
    var score = totalW ? Math.round(reads.reduce(function (s, r) { return s + r.score; }, 0) / totalW * 100) : 0;
    var cal = (liveEnv && liveEnv.calendar) || { state: "clear", stateNote: "", next: null, upcoming: [] };
    var stateLabel = cal.state === "blackout" ? "SIT ON HANDS"
      : score >= 35 ? "RISK-ON — BTC BID" : score >= 15 ? "LEAN BULLISH"
      : score <= -35 ? "RISK-OFF — BTC OFFERED" : score <= -15 ? "LEAN BEARISH" : "MIXED — BTC CHOP";
    var gateEffects = [];
    if (cal.state === "blackout") gateEffects.push("Macro calendar blackout forces WAIT + $0 risk, BTC included.");
    if (cal.state === "caution") gateEffects.push("Calendar caution caps grade at B and halves $ risk.");
    if (score <= -35) gateEffects.push("Hostile composite caps longs at Grade B, halves $ risk.");
    if (score >= 35) gateEffects.push("Supportive composite caps shorts at Grade B, halves $ risk.");
    return { score: score, state: stateLabel, reads: reads, calendar: cal,
      gateEffects: gateEffects, seedAgeH: seedAgeH === null ? null : Math.round(seedAgeH * 10) / 10,
      summary: "BTC environment " + (score >= 0 ? "+" : "") + score + " (" + stateLabel + ") — " +
        reads.filter(function (r) { return r.score !== 0; }).length + " of " + reads.length +
        " votes directional. Same composite gates as ES/NQ: hostile environment caps grade and halves $ risk." };
  }
  function btcSizing(btc, risk, now, env) {
    var px = btc.price, goal = (risk.settings && risk.settings.goal) || 500;
    var cap = (risk.settings && risk.settings.perTradeCap) || 100;
    var dir = btc.signal.indexOf("LONG") >= 0 ? 1 : btc.signal.indexOf("SHORT") >= 0 ? -1 : 0;
    var scalpOk = btc.signal === "LONG SCALP OK" || btc.signal === "SHORT SCALP OK";
    var trendState = btc.signal === "TREND LONG" || btc.signal === "TREND SHORT";
    var plannedRisk = scalpOk || trendState
      ? (btc.grade === "A" ? cap : btc.grade === "B" ? Math.round(cap * 0.75) : Math.round(cap * 0.5))
      : 0;
    /* same gates as ES/NQ: calendar caution / hostile composite halve $ risk */
    var gateFactor = 1;
    if (env && env.calendar && env.calendar.state === "caution") gateFactor *= 0.5;
    if (env && ((dir > 0 && env.score <= -35) || (dir < 0 && env.score >= 35))) gateFactor *= 0.5;
    plannedRisk = Math.round(plannedRisk * gateFactor);
    var riskNow = scalpOk ? plannedRisk : 0;
    var invDist = px !== null && btc.invalidation !== null ? Math.abs(px - btc.invalidation) : 200;
    var tgtDist = px !== null && btc.target !== null ? Math.abs(btc.target - px) : 200;
    var NOTIONAL_CAP = 50000;
    function row(r) {
      var qty = invDist > 0 ? r / invDist : 0;
      var capped = false;
      if (px && qty * px > NOTIONAL_CAP) { qty = NOTIONAL_CAP / px; capped = true; }
      return { riskDollars: r, actualRisk: Math.round(qty * invDist), capped: capped,
        qtyBtc: Math.round(qty * 10000) / 10000,
        notional: Math.round(qty * (px || 0)),
        moveToGoal: qty > 0 ? Math.round(goal / qty) : null,
        moveToGoalPct: qty > 0 && px ? Math.round(goal / qty / px * 10000) / 100 : null,
        targetPays: Math.round(qty * tgtDist) };
    }
    var main = row(plannedRisk || Math.round(cap / 2));
    return { dailyGoal: goal, perTradeCap: cap, dir: dir,
      riskNow: riskNow, plannedRisk: plannedRisk,
      qtyBtc: main.qtyBtc, notional: main.notional,
      invDist: Math.round(invDist), tgtDist: Math.round(tgtDist),
      invDistPct: px ? Math.round(invDist / px * 10000) / 100 : null,
      tgtDistPct: px ? Math.round(tgtDist / px * 10000) / 100 : null,
      moveToGoal: main.moveToGoal, moveToGoalPct: main.moveToGoalPct,
      targetPays: main.targetPays,
      rows: [25, 50, 75, 100].map(row),
      entryZones: (btc.sizing && btc.sizing.entryZones) || [],
      assumption: "Dollar sizing: $ risk to invalidation ÷ $ distance = BTC quantity; notional = qty × price. " +
        "$1 move = $1 per BTC held (spot/perp, no leverage assumed, fees/funding excluded). " +
        "Grade bands: A $" + cap + " / B $" + Math.round(cap * 0.75) + " / C $" + Math.round(cap * 0.5) +
        " max risk toward the $" + goal + " goal; notional capped at $50,000 so a tight invalidation " +
        "cannot imply outsized exposure (actual $ risk then runs below plan). Analysis only — no orders placed.",
      waitGuidance: scalpOk
        ? "GO window open (Grade " + (btc.grade || "C") + ") — risk $" + riskNow + " to invalidation " +
          (btc.invalidation !== null ? "$" + Math.round(btc.invalidation) : "—") + " (" + main.qtyBtc +
          " BTC, ~$" + main.notional.toLocaleString("en-US") + " notional); target pays ~$" + main.targetPays + "."
        : trendState
          ? "WAIT for the pullback trigger — planned $" + plannedRisk + " risk only on confirmation at a level; $0 until then. Chasing mid-range risks the goal for a worse entry."
          : "WAIT — " + btc.signal.toLowerCase() + " environment. $0 risk; the $" + goal +
            " goal comes from 1–3 good trades, and this is not one yet." };
  }

  /* Gold signal card (Fresh Dec 16): standalone Gold/BTC dashboards paused to
   * save Hyperliquid budget; gold rides the BTC section as a smaller card.
   * Same AND-gate engine on xyz:GOLD proxy candles, ORB stripped (24h metal,
   * no equity open), staggered with the BTC pull. Analysis only. */
  function computeGold(goldC, risk, now) {
    var E = root.MVEngine;
    if (!goldC || !goldC.length) return null;
    var sess = Object.assign({}, E.sessionInfo(now), { cmeOpen: true });
    var prev = state.prevGold || {};
    var g = E.computeInstrument({ symbol: "GOLD", coin: "xyz:GOLD", candles: goldC,
      fut: { price: null, changePct: null, at: null, prevClose: null, daily: [] },
      sess: sess, now: now, risk: risk,
      prevRegime: prev.regime || null, prevRegimeChangedAt: prev.regimeChangedAt || null,
      trades: null });
    var trig = (g.reasons || []).filter(function (r) { return r.indexOf("Trigger:") === 0; })[0] || "";
    if (trig.indexOf("ORB confirmed") >= 0 && trig.indexOf("FVG") < 0 &&
        trig.indexOf("BOS") < 0 && trig.indexOf("sweep") < 0 &&
        (g.signal === "LONG SCALP OK" || g.signal === "SHORT SCALP OK")) {
      g.signal = g.signal.indexOf("LONG") >= 0 ? "TREND LONG" : "TREND SHORT";
      g.grade = "B";
    }
    g.reasons = (g.reasons || []).filter(function (r) { return r.indexOf("ORB:") !== 0; });
    g.killConditions = (g.killConditions || []).filter(function (k) { return k.indexOf("ORB") < 0; });
    g.orb = null;
    state.prevGold = g;
    return { signal: g.signal, grade: g.grade, regime: g.regime,
      regimeScore: g.regimeScore, price: g.price, vwap: g.vwap,
      vwapSide: g.vwapSide, target: g.target, invalidation: g.invalidation,
      reasons: (g.reasons || []).slice(0, 4), asOf: now,
      source: "Hyperliquid xyz:GOLD proxy candles (live, in-page engine) — proxy, not a COMEX print" };
  }
  function computeBtc(seed, btcC, ctxs, tradesRaw, fng, liveEnv, risk, now) {
    var E = root.MVEngine, X = root.MVExtras;
    if (!btcC || !btcC.length) return null;
    var sess = Object.assign({}, E.sessionInfo(now), { cmeOpen: true,
      phase: cryptoClock(now).phase + " (BTC 24/7)" });
    var prev = state.prevBtc || {};
    var btc = E.computeInstrument({ symbol: "BTC", coin: "BTC", candles: btcC,
      fut: { price: null, changePct: null, at: null, prevClose: null, daily: [] },
      sess: sess, now: now, risk: risk,
      prevRegime: prev.regime || null, prevRegimeChangedAt: prev.regimeChangedAt || null,
      trades: tradesRaw ? tradesRaw.map(function (t) {
        return { side: t.side, px: +t.px, sz: +t.sz, time: t.time };
      }).filter(function (t) { return isFinite(t.px) && isFinite(t.sz); }) : null });
    /* NO ORB for BTC (24/7): strip ORB trigger/target/reasons from the read. */
    var trig = (btc.reasons || []).filter(function (r) { return r.indexOf("Trigger:") === 0; })[0] || "";
    var orbOnlyTrigger = trig.indexOf("ORB confirmed") >= 0 &&
      trig.indexOf("FVG") < 0 && trig.indexOf("BOS") < 0 && trig.indexOf("sweep") < 0;
    if (orbOnlyTrigger && (btc.signal === "LONG SCALP OK" || btc.signal === "SHORT SCALP OK")) {
      btc.signal = btc.signal.indexOf("LONG") >= 0 ? "TREND LONG" : "TREND SHORT";
      btc.grade = "B";
      btc.archetype = "Trend regime — scalp pullbacks only (ORB excluded for BTC)";
    }
    if ((btc.archetype || "").indexOf("ORB") >= 0)
      btc.archetype = btc.archetype.replace(/ORB confirmed continuation \(two healthy candles\)/,
        "Trend continuation");
    if ((btc.targetNote || "").indexOf("ORB") >= 0 && btc.price !== null) {
      var d0 = btc.signal.indexOf("LONG") >= 0 ? 1 : -1;
      btc.target = Math.round(btc.price + d0 * 200);
      btc.targetNote = "standard $200 scalp target (BTC dollar-scaled, uncalibrated)";
    }
    btc.reasons = (btc.reasons || []).filter(function (r) { return r.indexOf("ORB:") !== 0; });
    btc.killConditions = (btc.killConditions || []).filter(function (k) { return k.indexOf("ORB") < 0; });
    btc.orb = null;
    btc.dec = 0;
    btc.proxyCoin = "BTC";
    btc.priceSource = "Hyperliquid BTC perp (live, in-page engine) — real BTC, 24/7";
    var ctx = null;
    if (ctxs && ctxs[0] && ctxs[1]) {
      var names = ctxs[0].universe.map(function (u) { return u.name; });
      ["BTC", "ETH", "SOL"].forEach(function (s) {
        var ix = names.indexOf(s);
        if (ix >= 0 && s === "BTC") ctx = ctxs[1][ix];
      });
      state.btcAlts = ["ETH", "SOL"].map(function (s) {
        var ix = names.indexOf(s), c = ix >= 0 ? ctxs[1][ix] : null;
        var prevDay = c && isFinite(+c.prevDayPx) ? +c.prevDayPx : null;
        var mark = c && isFinite(+c.markPx) ? +c.markPx : null;
        return { symbol: s, price: mark,
          changePct: mark !== null && prevDay ? (mark - prevDay) / prevDay * 100 : null };
      });
    }
    var prevDayPx = ctx && isFinite(+ctx.prevDayPx) ? +ctx.prevDayPx : null;
    btc.dayChangePct = btc.price !== null && prevDayPx
      ? Math.round((btc.price - prevDayPx) / prevDayPx * 10000) / 100 : null;
    btc.prevDayPx = prevDayPx;
    btc.ctx = ctx ? { fundingPct: isFinite(+ctx.funding) ? +ctx.funding * 100 : null,
      openInterest: isFinite(+ctx.openInterest) ? +ctx.openInterest : null,
      premiumPct: isFinite(+ctx.premium) ? +ctx.premium * 100 : null,
      markPx: isFinite(+ctx.markPx) ? +ctx.markPx : null,
      oraclePx: isFinite(+ctx.oraclePx) ? +ctx.oraclePx : null,
      dayNtlVlm: isFinite(+ctx.dayNtlVlm) ? +ctx.dayNtlVlm : null } : null;
    var dayStart = E.etWallToMs(E.etParts(now).y, E.etParts(now).m, E.etParts(now).d, 0, 0);
    var dayC = btcC.filter(function (c) { return c.t >= dayStart; });
    if (dayC.length < 30) dayC = btcC.slice(-720);
    /* BTC trades 24/7 — chart/absorption candles must cross ET midnight.
       Day-truncating c1 left only 30-39 candles at 12:30-12:39 AM ET,
       under the Absorption Meter's 40-candle floor ("Not enough candles
       yet" Dec 29 12:36 AM, was fine before midnight). dayC still drives
       bounce/zones; c1/candles5m take the rolling window. Self-heals. */
    var c1 = btcC.slice(-90);
    btc.candles1m = c1.map(function (c) { return [c.t, c.o, c.h, c.l, c.c, c.v || 0]; });
    btc.candles5m = X.agg5(btcC.slice(-720)).slice(-72)
      .map(function (c) { return [c.t, round2(c.o), round2(c.h), round2(c.l), round2(c.c), c.v || 0]; });
    var closes = c1.map(function (c) { return c.c; });
    btc.emaSeries9 = emaSeries(closes, 9); btc.emaSeries21 = emaSeries(closes, 21);
    btc.bounce = prev.bounce;
    try { X.recomputeBounce(btc, dayC, now); } catch (e) { /* zones/bounce stand down */ }
    if (btc.zones) btc.zones.note = "Supply/demand from live BTC perp candles (base + departure) — uncalibrated proposal, grade forward.";
    var dirNow = btc.signal.indexOf("LONG") >= 0 ? 1 : btc.signal.indexOf("SHORT") >= 0 ? -1 : 0;
    if (dirNow !== 0 && btc.price !== null && btc.invalidation !== null &&
        (btc.invalidation - btc.price) * dirNow > 0) {
      var anchorLvl = dirNow > 0 ? btc.nearestBelow : btc.nearestAbove;
      btc.invalidation = anchorLvl ? Math.round(anchorLvl.price - dirNow * 25) : null;
      btc.reasons.push("Invalidation reset to the nearest level on the correct side of price (trigger anchor had already been crossed).");
    }
    var env = buildBtcEnv(btc, ctx, fng, seed, liveEnv, now);
    E.applyEnvironment(btc, env, true);
    btc.sizing = btcSizing(btc, risk, now, env);
    /* companion backtested levels into the levels list (display; seed-labeled) */
    var bs = seed.payload.btcSeed || null;
    if (bs && bs.levels && btc.price !== null) {
      bs.levels.slice(0, 8).forEach(function (l) {
        btc.levels.push({ name: l.label, price: Math.round(l.price),
          dist: Math.round(l.price - btc.price),
          source: "BTC Companion backtested level · " + l.touches + " touches · reversal " +
            (l.reversalRate !== null && l.reversalRate !== undefined
              ? Math.round(l.reversalRate * 100) + "%" : "—") });
      });
      btc.levels.sort(function (a, b) { return Math.abs(a.dist) - Math.abs(b.dist); });
    }
    if (prevDayPx !== null && btc.price !== null) {
      btc.levels.push({ name: "Prior day price (HL)", price: Math.round(prevDayPx),
        dist: Math.round(prevDayPx - btc.price), source: "Hyperliquid prevDayPx (live)" });
      btc.levels.sort(function (a, b) { return Math.abs(a.dist) - Math.abs(b.dist); });
    }
    /* Display-only BTC pressure chips: real Hyperliquid perp candle volume
     * + merged aggressor-side tape. Failed/staggered pulls keep cached tape;
     * computePressure labels stale/unavailable honestly. No vote/grade/size. */
    var seedBtcInst = ((seed.payload.btc || {}).instrument) || {};
    btc.pressureTrades = mergeTrades("BTC", tradesRaw,
      seedBtcInst.pressureTrades, now);
    btc._pressureCandles = btcC.slice(-180);
    try { btc.pressureChips = X.computePressure(btc, now); }
    catch (e) { btc.pressureChips = { status: "unavailable", events: [],
      reason: "pressure unavailable — detector error",
      method: "Hyperliquid perp" }; }
    state.prevBtc = btc;
    return { instrument: btc, environment: env, clock: cryptoClock(now), asOf: now };
  }

  function round2(n) { return Math.round(n * 100) / 100; }
  function roundDec(n, d) { var m = Math.pow(10, d); return Math.round(n * m) / m; }
  function emaSeries(vals, n) {
    var k = 2 / (n + 1), out = [], e = null;
    vals.forEach(function (v) { e = e === null ? v : v * k + e * (1 - k); out.push(round2(e)); });
    return out;
  }

  root.MVLive = { computeLive: computeLive, state: state };
  if (typeof module !== "undefined" && module.exports) module.exports = root.MVLive;
})(typeof window !== "undefined" ? window : globalThis);
