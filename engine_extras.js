/* Market Vision in-page engine, piece 2: JS port of build_data.py builder logic.
 *
 * Ported faithfully (same thresholds, labels, detail strings, mutation style):
 *   recompute_zones, recompute_bounce (incl. live VWAP/EMA update), _agg5,
 *   _mag_orb, build_mag7 core (score/grade/signal/regime/target/invalidation/
 *   bounce/risk/env), build_session_clock, recompute_derived sizing/entry-zone
 *   math (incl. GRADE_BAND).
 *
 * Excluded by design (caller fetches, values passed in; no keys/secrets here):
 *   - Finnhub quote fetch      -> quotes passed to buildMag7
 *   - mag7_news fetch          -> previous news preserved, caller may overwrite
 *   - yahoo_anchor fetch       -> anchor passed to recomputeDerived
 *   - Hyperliquid candle fetch -> session candles passed in as [{t,o,h,l,c,v}]
 *     (t = epoch ms; o/h/l/c/v numbers, v may be omitted -> treated as 0)
 *
 * API (all functions mutate the instrument/name/data objects like the Python
 * versions and take nowMs instead of calling time.time(); nowMs defaults to
 * Date.now() when omitted):
 *   recomputeZones(i, sess, atr, dec, nowMs)        -> i.zones
 *   recomputeBounce(i, sess, nowMs)                 -> mutates i (vwap/ema/zones/bounce)
 *        sess optional: falls back to i._sessionCandles, then i.candles1m.
 *        i.candles1m / i.candles5m are [t,o,h,l,c] arrays as in data.json;
 *        when absent they are derived from sess (c1 = sess, c5 = agg5(sess)).
 *        Caller should refresh candles1m/5m before calling, as the builder does.
 *   agg5(sess)                                      -> [{t,o,h,l,c,v}] 5m buckets
 *   magOrb(n, sess, nowMs)                          -> mutates n.orb; sess must
 *        already be scaled to underlying dollars (buildMag7 scales for you).
 *   buildMag7(data, quotes, nowMs, opts)            -> data.payload.mag7
 *        quotes: [{symbol,price,change,changePct,dayHigh,dayLow,dayOpen,
 *                  prevClose,quoteAt,volume}] (Finnhub shape from the builder).
 *        Session candles per name, first match wins:
 *          opts.candlesBySymbol[sym], quote.sessionCandles, quote.sess.
 *        Passed candles are RAW proxy candles: scaled by price/lastClose
 *        exactly like the builder, setting proxyPrice/proxyBasisPct.
 *        Pass opts.preScaled=true if candles are already in underlying $.
 *        Degraded fallback: with no session candles but quote.candles1m
 *        ([t,o,h,l,c] arrays, already scaled, no volume) those are used as
 *        the session (VWAP then stays null, ORB may await data). With no
 *        candles at all the Python WAIT/C/0 branch applies. opts.goal /
 *        opts.cap override data.pnl.settings goal/perTradeCap.
 *   buildSessionClock(data, nowMs)                  -> data.payload.sessionClock
 *   recomputeDerived(data, nowMs, anchors)          -> data
 *        anchors: {ES:{price,at}, NQ:{price,at}} (or [price, at] pairs);
 *        a missing anchor leaves that instrument's futures* fields untouched,
 *        matching the builder's fail-open Yahoo fetch.
 *   `data` is the full {build,payload,pnl,...} object; a bare payload object
 *   (with .instruments) is also accepted and mutated in place.
 *
 * Python-isms preserved: round-half-even rounding, floor division, float
 * string forms in detail text ("148.0 pts", "7009.0–7016.1"), stale-field
 * persistence where the builder only writes conditionally (waitGuidance,
 * nearestAbove/Below, vwapBands extras, rewardGoalPct, ...), and known
 * quirks (supply-overhead/demand-test only computed for up-bounces; EMA
 * stack fallback reads stack5m; relVolume 0 excluded from env average).
 * Safe guards only where Python would raise (missing signal/candles).
 *
 * Analysis only. Proxy-derived levels are uncalibrated proposals, never a
 * CME/underlying print claim. No network, no credentials, no order logic.
 */
(function (root) {
  "use strict";

  var GRADE_BAND = { A: [15, 20], B: [8, 12], C: [3, 5] };
  var MAG7_NAMES = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "QQQ"];
  var MAG7_PROXY = {};
  MAG7_NAMES.forEach(function (s) { MAG7_PROXY[s] = "xyz:" + s; });
  MAG7_PROXY.QQQ = "xyz:XYZ100"; // no xyz:QQQ; XYZ100 scaled to QQQ price

  /* ---------- Python-compatible number helpers ---------- */

  // Python round(x, dec): correctly rounded decimal of the exact binary
  // double, half-even only on an exact binary tie. Number#toFixed already
  // rounds the exact binary value (half up); adjust exact ties to even.
  // (Naive x*10^dec scaling misrounds e.g. 70.85000000000036 -> 70.8 and
  // 0.715 -> 0.72; Python gives 70.9 and 0.71, as does this.)
  function pyRound(x, dec) {
    if (x === null || x === undefined || !isFinite(x)) return x;
    dec = dec || 0;
    if (Math.abs(x) >= 1e15) return x; // beyond toFixed precision; unused here
    var s = x.toFixed(dec);
    if (isExactTie(x, dec)) {
      var digits = s.replace("-", "").replace(".", "");
      if (parseInt(digits.charAt(digits.length - 1), 10) % 2 === 1) {
        var v = parseFloat(s) - (x < 0 ? -1 : 1) * Math.pow(10, -dec);
        s = v.toFixed(dec);
      }
    }
    var out = parseFloat(s);
    return out === 0 ? 0 : out; // avoid -0 (Python json prints -0.0; harmless)
  }

  // Exact binary tie check: is |x| * 10^dec exactly N + 0.5? Decompose the
  // double (x = m * 2^e) and test with BigInt, so near-ties like 0.715
  // (binary value just below the decimal) are not mistaken for ties.
  function isExactTie(x, dec) {
    if (x === 0 || typeof BigInt === "undefined") return false;
    var buf = new DataView(new ArrayBuffer(8));
    buf.setFloat64(0, Math.abs(x));
    var hi = buf.getUint32(0), lo = buf.getUint32(4);
    var expBits = (hi >>> 20) & 0x7ff;
    if (expBits === 0 || expBits === 0x7ff) return false; // subnormal/inf/nan
    var m = (BigInt(hi & 0xfffff) << 32n) | BigInt(lo) | (1n << 52n);
    var e = expBits - 1075; // x = m * 2^e
    var n = m * (5n ** BigInt(dec)); // x * 10^dec = n * 2^(e+dec)
    var shift = e + dec;
    if (shift >= 0) return false;
    var denom = 1n << BigInt(-shift);
    return (n % denom) * 2n === denom;
  }

  // Python f"{x:.dec f}" / f"{x:+.dec f}" formatting.
  function fmtFixed(x, dec, sign) {
    var v = pyRound(x, dec);
    var s = Math.abs(v).toFixed(dec);
    if (v < 0 || (v === 0 && x < 0)) return "-" + s;
    return (sign ? "+" : "") + s;
  }

  // Python str(round(x, dec)): trims trailing zeros, keeps one decimal.
  function pyStrDec(x, dec) {
    var s = pyRound(x, dec).toFixed(dec);
    if (s.indexOf(".") >= 0) s = s.replace(/0+$/, "").replace(/\.$/, ".0");
    else s += ".0"; // str(round(148.0, 0)) == "148.0" in Python
    return s;
  }

  // Python f"{x:,.dec f}" thousands formatting.
  function fmtThousands(x, dec) {
    var s = fmtFixed(x, dec), neg = s.charAt(0) === "-";
    if (neg) s = s.slice(1);
    var parts = s.split(".");
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return (neg ? "-" : "") + parts.join(".");
  }

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function truthy(v) { return !!v; } // Python truthiness for our value shapes

  function emaLast(vals, n) {
    if (!vals.length) return null;
    var k = 2 / (n + 1), e = vals[0];
    for (var j = 1; j < vals.length; j++) e = vals[j] * k + e * (1 - k);
    return e;
  }

  /* ---------- America/New_York time helpers (Intl, no deps) ---------- */

  var etFmt = null;
  function etParts(ms) {
    if (!etFmt) {
      etFmt = new Intl.DateTimeFormat("en-US", {
        timeZone: "America/New_York", hourCycle: "h23",
        year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit"
      });
    }
    var p = {};
    etFmt.formatToParts(new Date(ms)).forEach(function (x) {
      if (x.type !== "literal") p[x.type] = parseInt(x.value, 10);
    });
    p.hour = p.hour % 24;
    return p;
  }

  // Epoch ms for an ET wall-clock time (minutes after ET midnight) on the
  // ET calendar date containing refMs.
  function etAtMinutes(refMs, mins) {
    var p = etParts(refMs);
    var guess = Date.UTC(p.year, p.month - 1, p.day, Math.floor(mins / 60), mins % 60, 0);
    for (var k = 0; k < 3; k++) {
      var q = etParts(guess);
      var asUTC = Date.UTC(q.year, q.month - 1, q.day, q.hour, q.minute, q.second);
      var off = asUTC - guess; // ET offset from UTC at guess
      var next = Date.UTC(p.year, p.month - 1, p.day, Math.floor(mins / 60), mins % 60, 0) - off;
      if (next === guess) break;
      guess = next;
    }
    return guess;
  }

  function fmtEt(ms) { // Python "%-I:%M %p"
    var p = etParts(ms);
    var h = p.hour % 12; if (h === 0) h = 12;
    var mm = (p.minute < 10 ? "0" : "") + p.minute;
    return h + ":" + mm + " " + (p.hour < 12 ? "AM" : "PM");
  }
  function hmEt(ms) { // Python "%H:%M"
    var p = etParts(ms);
    return (p.hour < 10 ? "0" : "") + p.hour + ":" + (p.minute < 10 ? "0" : "") + p.minute;
  }
  var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  function dateLabelEt(ms) { // Python "%b %-d"
    var p = etParts(ms);
    return MONTHS[p.month - 1] + " " + p.day;
  }

  function payloadOf(data) {
    return (data && data.payload) ? data.payload : data;
  }
  function nowOr(nowMs) { return (nowMs === undefined || nowMs === null) ? Date.now() : nowMs; }

  /* ---------- recompute_zones ---------- */

  function recomputeZones(i, sess, atr, dec, nowMs) {
    nowMs = nowOr(nowMs);
    sess = sess || [];
    // aggregate session 1m -> 5m
    var buckets = {};
    sess.forEach(function (c) {
      var k = c.t - (c.t % 300000);
      var b = buckets[k];
      if (!b) { b = buckets[k] = { t: k, o: c.o, h: c.h, l: c.l, c: c.c }; }
      b.h = Math.max(b.h, c.h); b.l = Math.min(b.l, c.l); b.c = c.c;
    });
    var c5 = Object.keys(buckets).map(Number).sort(function (a, b) { return a - b; })
      .map(function (k) { return buckets[k]; });
    var px = i.price;
    var found = [];

    function scan(baseLen, depLen, maxBaseAtr, stepMs, timeframe, rangeSub) {
      var list = timeframe === "5m" ? c5 : sess;
      // Python bounds verbatim: range(len(c5)-4) and range(len(sess)-8).
      // Note the 1m bound is one short of the last fitting base — preserved.
      for (var ix = 0; ix < list.length - rangeSub; ix++) {
        var base = list.slice(ix, ix + baseLen);
        var hi = Math.max.apply(null, base.map(function (c) { return c.h; }));
        var lo = Math.min.apply(null, base.map(function (c) { return c.l; }));
        if (hi - lo > maxBaseAtr * atr || hi - lo <= 0) continue;
        var dep = list.slice(ix + baseLen, ix + baseLen + depLen);
        var up = Math.max.apply(null, dep.map(function (c) { return c.c; })) - hi;
        var dn = lo - Math.min.apply(null, dep.map(function (c) { return c.c; }));
        var kind, strength;
        if (up >= 0.6 * atr && up > dn) { kind = "demand"; strength = up / atr; }
        else if (dn >= 0.6 * atr) { kind = "supply"; strength = dn / atr; }
        else continue;
        var created = dep[dep.length - 1].t + stepMs;
        var after = sess.filter(function (c) { return c.t >= created; });
        // distinct test episodes (entries into zone), not minutes
        var episodes = 0, inside = false;
        after.forEach(function (c) {
          var nowIn = c.l <= hi && c.h >= lo;
          if (nowIn && !inside) episodes += 1;
          inside = nowIn;
        });
        var broken = after.some(function (c) {
          return kind === "demand" ? c.c < lo : c.c > hi;
        });
        var z = {
          kind: kind, low: pyRound(lo, dec), high: pyRound(hi, dec),
          mid: pyRound((lo + hi) / 2, dec), createdAt: created,
          strengthAtr: pyRound(strength, 2),
          freshness: broken ? "broken" : (episodes === 0 ? "untested" : "tested x" + episodes),
          tests: episodes, broken: broken
        };
        if (timeframe === "1m") z.timeframe = "1m";
        found.push(z);
      }
    }
    scan(3, 2, 1.3, 300000, "5m", 4);
    scan(5, 3, 0.7, 60000, "1m", 8); // 1m bases too — trend days form few 5m bases
    found.forEach(function (z) { if (!z.timeframe) z.timeframe = "5m"; });

    // dedupe overlapping same-kind zones: keep strongest, then newest
    found.sort(function (a, b) {
      return (b.strengthAtr - a.strengthAtr) || (b.createdAt - a.createdAt);
    });
    var kept = [];
    found.forEach(function (z) {
      var overlap = kept.some(function (k) {
        return z.kind === k.kind && z.low <= k.high && z.high >= k.low;
      });
      if (!overlap) kept.push(z);
    });
    var live = kept.filter(function (z) { return !z.broken; });
    live.forEach(function (z) {
      z.distPts = pyRound(px < z.low ? z.low - px : px > z.high ? z.high - px : 0, dec);
      z.inZone = z.low <= px && px <= z.high;
    });
    var demand = live.filter(function (z) {
      return z.kind === "demand" && z.high <= px + 0.1 * atr;
    }).sort(function (a, b) { return Math.abs(a.distPts) - Math.abs(b.distPts); });
    var supply = live.filter(function (z) {
      return z.kind === "supply" && z.low >= px - 0.1 * atr;
    }).sort(function (a, b) { return Math.abs(a.distPts) - Math.abs(b.distPts); });
    i.zones = {
      demand: demand.slice(0, 3), supply: supply.slice(0, 3),
      nearestDemand: demand.length ? demand[0] : null,
      nearestSupply: supply.length ? supply[0] : null,
      all: live.slice().sort(function (a, b) { return a.createdAt - b.createdAt; }).slice(-8),
      asOf: nowMs,
      note: "Proxy-derived supply/demand (base + departure, 5m) — uncalibrated proposal, grade forward. Levels are proxy; futures estimate = proxy + shift."
    };
    return i.zones;
  }

  /* ---------- recompute_bounce (incl. VWAP/EMA update) ---------- */

  function candleObjs(arr) {
    return (arr || []).map(function (c) {
      if (Array.isArray(c)) return { t: c[0], o: c[1], h: c[2], l: c[3], c: c[4], v: +(c[5] || 0) };
      return { t: c.t, o: +c.o, h: +c.h, l: +c.l, c: +c.c, v: +(c.v || 0) };
    });
  }


  /* Exact-CME bounce inputs: fresh tastytrade snapshot (<=7m, same window
   * as exact headline) with >=30 exact 1m candles whose latest bar is
   * <=10m old. Returns null -> proxy bounce path, labeled proxy. Exact
   * path never mutates i.vwap/i.ema/i.zones (main-signal fields stay
   * proxy-engine); bounce-local VWAP/EMA/zones ride on i.bounce. */
  function exactBounceInputs(i, nowMs) {
    if (!i || (i.symbol !== "ES" && i.symbol !== "NQ")) return null;
    var ex = i.exactCme;
    if (!ex || ex.last == null || !ex.receivedAtMs) return null;
    if (nowMs - ex.receivedAtMs > 7 * 60000) return null;
    var bars = candleObjs(ex.candles1m || []).filter(function (c) {
      return isFinite(c.t) && isFinite(c.o) && isFinite(c.h) &&
        isFinite(c.l) && isFinite(c.c) && c.c > 0 && c.t <= nowMs + 60000;
    }).sort(function (a, b) { return a.t - b.t; });
    var byT = {};
    bars.forEach(function (c) { byT[c.t] = c; });
    bars = Object.keys(byT).map(function (k) { return byT[k]; })
      .sort(function (a, b) { return a.t - b.t; });
    if (bars.length < 30) return null;
    if (nowMs - bars[bars.length - 1].t > 10 * 60000) return null;
    return { ex: ex, px: ex.last, bars: bars,
             tape: (ex.tape && ex.tape.windowEndMs &&
                    nowMs - ex.tape.windowEndMs <= 4 * 60000 &&
                    ex.tape.deltaPct != null) ? ex.tape : null };
  }

  function recomputeBounce(i, sess, nowMs) {
    nowMs = nowOr(nowMs);
    var dec = i.symbol === "ES" ? 1 : 0;
    var exact = exactBounceInputs(i, nowMs);
    var px = exact ? exact.px : i.price;
    sess = exact ? exact.bars
      : candleObjs(sess && sess.length ? sess : (i._sessionCandles || []));
    var c1 = exact ? exact.bars : candleObjs(i.candles1m || []);
    var c5 = exact ? agg5(exact.bars) : candleObjs(i.candles5m || []);
    if (!sess.length) sess = c1;
    if (!c1.length && sess.length) c1 = sess;          // derived (see header)
    if (!c5.length && sess.length) c5 = agg5(sess);    // derived (see header)
    if (!sess.length || !c1.length) return;

    // --- live VWAP + EMAs (seed values freeze; recompute every build) ---
    var tv = 0, vv = 0;
    sess.forEach(function (c) { tv += ((c.h + c.l + c.c) / 3) * c.v; vv += c.v; });
    var bounceVwap = null;
    if (exact) {
      bounceVwap = exact.ex.sessionVwap != null ? exact.ex.sessionVwap
        : (vv > 0 ? pyRound(tv / vv, dec) : null);
    } else if (vv > 0) {
      i.vwap = pyRound(tv / vv, dec);
      i.vwapSide = px >= i.vwap ? "above VWAP" : "below VWAP";
      var vb = i.vwapBands || {};
      var sigma = (vb.upper1 || 0) - (vb.vwap || i.vwap);
      if (sigma > 0) {
        vb.vwap = i.vwap;
        vb.distPts = pyRound(px - i.vwap, dec);
        vb.z = pyRound((px - i.vwap) / sigma, 2);
        vb.upper1 = pyRound(i.vwap + sigma, dec);
        vb.lower1 = pyRound(i.vwap - sigma, dec);
        vb.upper2 = pyRound(i.vwap + 2 * sigma, dec);
        vb.lower2 = pyRound(i.vwap - 2 * sigma, dec);
        i.vwapBands = vb;
      }
    }
    var ema = exact ? {} : (i.ema || (i.ema = {}));
    [["m1", c1], ["m5", c5]].forEach(function (pair) {
      var closes = pair[1].map(function (c) { return c.c; });
      if (closes.length >= 50) {
        ema[pair[0]] = [9, 21, 50].map(function (n) { return pyRound(emaLast(closes, n), dec); });
      }
    });
    function stack(vals) {
      if (!vals || vals.length < 3) return ema.stack5m || "";
      if (px < vals[0] && vals[0] < vals[1] && vals[1] < vals[2]) return "bearish stack (price<9<21<50)";
      if (px > vals[0] && vals[0] > vals[1] && vals[1] > vals[2]) return "bullish stack (price>9>21>50)";
      return "mixed / transitioning stack";
    }
    if (ema.m1) {
      ema.stack1m = stack(ema.m1) +
        (c1.length >= 6 && px > c1[c1.length - 6].c ? " — price bouncing" : "");
    }
    if (ema.m5) ema.stack5m = stack(ema.m5);

    // --- bounce direction: against the prevailing trend ---
    var regime = i.regime || "", signal = i.signal || "";
    var downTrend = regime.indexOf("DOWN") >= 0 || signal.indexOf("SHORT") >= 0;
    var upTrend = regime.indexOf("UP") >= 0 || signal.indexOf("LONG") >= 0;
    if (!downTrend && !upTrend) {
      i.bounce = {
        state: "NONE", label: "No trend — no countertrend bounce layer",
        detail: "Regime is not trending; bounce layer stands down.",
        source: exact ? "exact-cme" : "proxy", asOf: nowMs,
        note: exact
          ? "Countertrend layer only — main signal/regime unchanged. Exact CME candles/prices via tastytrade DXLink; uncalibrated priors, analysis only."
          : "Countertrend layer only — main signal/regime unchanged until engine flips it. Uncalibrated priors, proxy prices, analysis only."
      };
      return;
    }
    var d = downTrend ? 1 : -1; // bounce direction
    var atr = ((i.rangeAtr || {}).atr5m) || (dec ? 10 : 50);
    function extremeOf(list) {
      return list.reduce(function (best, c) {
        if (!best) return c;
        return d > 0 ? (c.l < best.l ? c : best) : (c.h > best.h ? c : best);
      }, null);
    }
    var extremeC = extremeOf(sess);
    var extreme = d > 0 ? extremeC.l : extremeC.h;
    var off = pyRound((px - extreme) * d, dec);
    // recent extreme (last 60m) — the bounce is measured off the push low/high
    var recent = sess.filter(function (c) { return c.t >= nowMs - 3600000; });
    if (!recent.length) recent = sess;
    var recC = extremeOf(recent);
    var recExtreme = d > 0 ? recC.l : recC.h;
    var offRecent = pyRound((px - recExtreme) * d, dec);

    function streak(candles, mins) {
      var closed = candles.filter(function (c) { return c.t + mins * 60000 <= nowMs; });
      var n = 0;
      for (var j = closed.length - 1; j >= 0; j--) {
        if ((closed[j].c - closed[j].o) * d > 0) n += 1; else break;
      }
      return { n: n, closed: closed };
    }
    var s1 = streak(c1, 1), s5 = streak(c5, 5);
    var green1 = s1.n, green5 = s5.n, closed1 = s1.closed;

    // swing structure on closed 1m (fractal, 2 bars each side)
    var swingsLo = [], swingsHi = [];
    for (var ix = 2; ix < closed1.length - 2; ix++) {
      var w = closed1.slice(ix - 2, ix + 3);
      if (closed1[ix].l === Math.min.apply(null, w.map(function (c) { return c.l; }))) swingsLo.push(closed1[ix]);
      if (closed1[ix].h === Math.max.apply(null, w.map(function (c) { return c.h; }))) swingsHi.push(closed1[ix]);
    }
    var higherLow = !!(d > 0 && swingsLo.length >= 2 &&
      swingsLo[swingsLo.length - 1].l > swingsLo[swingsLo.length - 2].l &&
      swingsLo[swingsLo.length - 1].t >= nowMs - 1800000);
    var lowerHigh = !!(d < 0 && swingsHi.length >= 2 &&
      swingsHi[swingsHi.length - 1].h < swingsHi[swingsHi.length - 2].h &&
      swingsHi[swingsHi.length - 1].t >= nowMs - 1800000);
    var hl = d > 0 ? higherLow : lowerHigh;
    var hlPrice = higherLow ? swingsLo[swingsLo.length - 1].l
      : lowerHigh ? swingsHi[swingsHi.length - 1].h : null;

    // sweep: wick through prior swing extreme, close back inside (last 20m)
    var sweep = null;
    closed1.forEach(function (c, idx) {
      if (c.t < nowMs - 1200000 || idx < 5) return;
      var prior = closed1.slice(Math.max(0, idx - 30), idx);
      if (d > 0) {
        var pLo = Math.min.apply(null, prior.map(function (x) { return x.l; }));
        if (c.l < pLo && c.c > pLo) {
          sweep = { at: c.t, price: pyRound(c.l, dec),
                    note: "liquidity sweep of prior low, closed back above" };
        }
      } else {
        var pHi = Math.max.apply(null, prior.map(function (x) { return x.h; }));
        if (c.h > pHi && c.c < pHi) {
          sweep = { at: c.t, price: pyRound(c.h, dec),
                    note: "liquidity sweep of prior high, closed back below" };
        }
      }
    });

    // BOS: close through most recent opposing swing
    var bos = null, lastClosed = closed1[closed1.length - 1];
    if (d > 0 && swingsHi.length && lastClosed &&
        lastClosed.c > swingsHi[swingsHi.length - 1].h) {
      bos = { at: lastClosed.t, level: pyRound(swingsHi[swingsHi.length - 1].h, dec),
              note: "BOS up — closed above last lower high" };
    }
    if (d < 0 && swingsLo.length && lastClosed &&
        lastClosed.c < swingsLo[swingsLo.length - 1].l) {
      bos = { at: lastClosed.t, level: pyRound(swingsLo[swingsLo.length - 1].l, dec),
              note: "BOS down — closed below last higher low" };
    }

    // VWAP reclaim progress
    var vwap = exact ? bounceVwap : i.vwap;
    var vwapDist = vwap ? pyRound((px - vwap) * d, dec) : null; // >0 = reclaimed
    var crossed = !!(vwap && closed1.slice(-15).some(function (c) {
      return (c.c - vwap) * d > 0;
    }));
    var vwapState;
    if (vwapDist !== null && vwapDist >= 0) vwapState = "VWAP reclaimed";
    else if (crossed) vwapState = "VWAP reclaim attempted, not held";
    else if (vwapDist !== null && vwapDist >= -0.5 * atr) vwapState = "VWAP reclaim attempt in range";
    else vwapState = "no VWAP reclaim attempt yet";

    var zones = exact
      ? recomputeZones({ price: px }, sess, atr, dec, nowMs)
      : recomputeZones(i, sess, atr, dec, nowMs);
    if (exact) zones.note = "Exact CME supply/demand (base + departure, exact 1m/5m candles) — uncalibrated proposal, grade forward. Levels are exact CME prices.";
    var nd = zones.nearestDemand, ns = zones.nearestSupply;
    // bounce quality: recent extreme tested demand / supply overhead caps target
    var demandTest = !!(nd && recExtreme <= nd.high + 0.3 * atr && d > 0);
    var supplyOverhead = !!(ns && d > 0);

    // --- state machine ---
    var watchPts = Math.max(0.75 * atr, dec ? 6 : 25);
    var structureOk = !!(hl || sweep || bos);
    var candlesOk = green1 >= 3 || green5 >= 2;
    var state;
    if (offRecent < watchPts && !candlesOk) state = "NONE";
    else if (bos && candlesOk && offRecent >= watchPts) state = "TRIGGERED";
    else if (offRecent >= watchPts && candlesOk && structureOk) state = "ALERT";
    else if (offRecent >= watchPts || candlesOk) state = "WATCH";
    else state = "NONE";
    var prev = i.bounce || {};
    // failed: was alerting, price made a fresh session extreme against bounce
    if ((prev.state === "ALERT" || prev.state === "TRIGGERED") && off <= 0) state = "FAILED";
    var changed = prev.state !== state;
    var label = {
      NONE: "No countertrend bounce",
      WATCH: "COUNTERTREND BOUNCE — WATCH",
      ALERT: "COUNTERTREND BOUNCE — ALERT",
      TRIGGERED: "COUNTERTREND BOUNCE — TRIGGERED",
      FAILED: "COUNTERTREND BOUNCE — FAILED"
    }[state];
    if (d < 0) label = label.replace("BOUNCE", "DIP");
    var isBtc = i.symbol === "BTC";
    var buf = isBtc ? 25 : dec ? 3 : 10;
    var inv = pyRound((hlPrice !== null ? hlPrice : recExtreme) - d * buf, dec);
    var riskPts = pyRound(Math.abs(px - inv), dec);
    var pv = dec ? 5 : 2;
    var micros = Math.max(1, Math.min(2, riskPts ? Math.floor(100 / (riskPts * pv)) : 1));
    var tgtPts = isBtc ? 200 : dec ? 10 : 25, tgtCapped = false;
    var target = pyRound(px + d * tgtPts, dec);
    if (d > 0 && ns && px < ns.low && ns.low < target) {
      target = pyRound(ns.low, dec); tgtPts = pyRound(target - px, dec); tgtCapped = true;
    }
    if (d < 0 && nd && px > nd.high && nd.high > target) {
      target = pyRound(nd.high, dec); tgtPts = pyRound(px - target, dec); tgtCapped = true;
    }
    var trendWord = downTrend ? "TREND DOWN" : "TREND UP";
    var detail =
      pyStrDec(offRecent, dec) + " pts off the " + (d > 0 ? "low" : "high") +
      " (" + fmtEt(recC.t) + " ET, session extreme " + pyStrDec(extreme, dec) + "); " +
      green1 + " green 1m / " + green5 + " green 5m closed candles; " +
      (higherLow ? "higher low " + pyStrDec(hlPrice, dec)
        : lowerHigh ? "lower high " + pyStrDec(hlPrice, dec) : "no higher low yet") + "; " +
      (sweep ? sweep.note : "no sweep") + "; " +
      (bos ? bos.note : "no BOS yet") + "; " + vwapState +
      (vwapDist !== null ? " (" + pyStrDec(Math.abs(vwapDist), dec) + " pts from VWAP)" : "") + ". " +
      (demandTest
        ? "Bounce off demand zone " + pyStrDec(nd.low, dec) + "–" + pyStrDec(nd.high, dec) +
          " (" + nd.freshness + ") — higher-quality countertrend scalp. " : "") +
      (supplyOverhead
        ? "Supply overhead " + pyStrDec(ns.low, dec) + "–" + pyStrDec(ns.high, dec) +
          " (" + ns.freshness + ", " + pyStrDec(Math.abs(ns.distPts), dec) +
          " pts up) caps the bounce target. " : "") +
      "Trend still " + trendWord + " until regime flips — scalp only, smaller size " +
      (isBtc ? "($100 max risk to invalidation)" : "(" + micros + " micros)") +
      ", tight invalidation " + pyStrDec(inv, dec) +
      ", first target " + pyStrDec(target, dec) +
      " (" + (tgtCapped ? pyStrDec(tgtPts, dec) : String(tgtPts)) + " pts). " +
      "Never fade size into the trend.";
    var tapeNote = null;
    if (exact && exact.tape) {
      var td = exact.tape.deltaPct, aligned = td * d;
      var absCand = !!(exact.tape.absorption && exact.tape.absorption.candidate);
      var aggDir = exact.tape.delta > 0 ? 1 : -1;
      if (absCand && aggDir === d)
        tapeNote = "Exact tape caution: bounce-side flow being absorbed (delta " + td + "%, heavy volume, little progress) — countertrend scalp fighting a wall.";
      else if (absCand && aggDir === -d)
        tapeNote = "Exact tape confirmation: trend-side flow being absorbed (delta " + td + "%) — absorption supports the bounce.";
      else if (aligned >= 20)
        tapeNote = "Exact tape confirmation: delta " + td + "% aligned with bounce direction.";
      else if (aligned <= -20)
        tapeNote = "Exact tape caution: delta " + td + "% still against bounce direction.";
      else
        tapeNote = "Exact tape neutral: delta " + td + "%.";
      detail += " " + tapeNote;
    }
    if (exact) detail += " [exact CME candles/price/VWAP/zones via tastytrade DXLink, " +
      exact.bars.length + " exact 1m bars; main signal still proxy engine]";
    i.bounce = {
      state: state, label: label, direction: d, detail: detail,
      source: exact ? "exact-cme" : "proxy", price: px,
      ema: exact ? ema : undefined, tapeNote: tapeNote,
      tapeDeltaPct: exact && exact.tape ? exact.tape.deltaPct : null,
      offExtremePts: off, offRecentExtremePts: offRecent,
      sessionExtreme: pyRound(extreme, dec), sessionExtremeAt: extremeC.t,
      recentExtreme: pyRound(recExtreme, dec), recentExtremeAt: recC.t,
      green1m: green1, green5m: green5,
      higherLow: higherLow, lowerHigh: lowerHigh,
      structureLevel: hlPrice !== null ? pyRound(hlPrice, dec) : null,
      sweep: sweep, bos: bos,
      vwap: vwap === undefined ? null : vwap, vwapDistPts: vwapDist, vwapState: vwapState,
      invalidation: inv, target: target, targetPts: tgtPts,
      riskPts: riskPts, suggestedMicros: micros,
      sizeLabel: isBtc ? "scalp only · $100 max risk" : undefined,
      watchThresholdPts: pyRound(watchPts, dec),
      stateChangedAt: changed ? nowMs : (prev.stateChangedAt !== undefined ? prev.stateChangedAt : nowMs),
      prevState: prev.state !== undefined ? prev.state : null, asOf: nowMs,
      demandTest: demandTest, supplyOverhead: supplyOverhead,
      nearestDemand: nd, nearestSupply: ns,
      note: exact
        ? "Countertrend layer only — main signal/regime unchanged until engine flips it. Exact CME candles/prices/VWAP/EMA/zones via tastytrade DXLink; uncalibrated priors, analysis only."
        : "Countertrend layer only — main signal/regime unchanged until engine flips it. Uncalibrated priors, proxy prices, analysis only."
    };
  }

  /* ---------- _agg5 / _mag_orb ---------- */

  function agg5(sess) {
    var buckets = {};
    (sess || []).forEach(function (c) {
      var k = c.t - (c.t % 300000);
      var b = buckets[k];
      if (!b) { b = buckets[k] = { t: k, o: c.o, h: c.h, l: c.l, c: c.c, v: 0 }; }
      b.h = Math.max(b.h, c.h); b.l = Math.min(b.l, c.l); b.c = c.c; b.v += (c.v || 0);
    });
    return Object.keys(buckets).map(Number).sort(function (a, b) { return a - b; })
      .map(function (k) { return buckets[k]; });
  }

  function magOrb(n, sess, nowMs) {
    nowMs = nowOr(nowMs);
    sess = sess || [];
    var orbC = sess.filter(function (c) {
      var hm = hmEt(c.t);
      return hm >= "09:30" && hm < "09:45";
    });
    var px = n.price;
    if (orbC.length < 10) {
      n.orb = {
        statusLabel: "ORB AWAITING DATA",
        detail: "Opening-range candles unavailable from proxy feed — not faked from delayed data.",
        high: null, low: null, mid: null, range: null, direction: 0,
        confirmCount: 0, inPlay: false, dateLabel: dateLabelEt(nowMs),
        official: false, downTargets: [], upTargets: []
      };
      return;
    }
    var hi = Math.max.apply(null, orbC.map(function (c) { return c.h; }));
    var lo = Math.min.apply(null, orbC.map(function (c) { return c.l; }));
    var rng = hi - lo;
    var marked = etAtMinutes(nowMs, 9 * 60 + 45);
    var o = {
      high: pyRound(hi, 2), low: pyRound(lo, 2), mid: pyRound((hi + lo) / 2, 2),
      range: pyRound(rng, 2), markedAt: marked, dateLabel: dateLabelEt(nowMs),
      official: hmEt(nowMs) >= "09:45",
      distToHigh: pyRound(px - hi, 2), distToLow: pyRound(px - lo, 2),
      targetUpHalf: pyRound(hi + 0.5 * rng, 2), targetUp1: pyRound(hi + rng, 2),
      targetDownHalf: pyRound(lo - 0.5 * rng, 2), targetDown1: pyRound(lo - rng, 2),
      upTargets: [0.5, 1].map(function (m) {
        return { multiple: m, price: pyRound(hi + m * rng, 2), reached: false };
      }),
      downTargets: [0.5, 1].map(function (m) {
        return { multiple: m, price: pyRound(lo - m * rng, 2), reached: false };
      }),
      healthyRule: "Healthy = full body beyond the line, body ≥60% of candle; a mostly-wick/struggling candle does not count.",
      events: []
    };
    function healthy(c, d) {
      if (c.h - c.l <= 0 || Math.abs(c.c - c.o) / (c.h - c.l) < 0.60) return false;
      return d < 0 ? (c.c < c.o && c.o < lo && c.c < lo)
                   : (c.c > c.o && c.o > hi && c.c > hi);
    }
    var found = null;
    [-1, 1].forEach(function (d) {
      if (found) return;
      var run = [];
      for (var j = 0; j < sess.length; j++) {
        var c = sess[j];
        if (c.t < marked) continue;
        run = healthy(c, d) ? run.concat([c]) : [];
        if (run.length >= 2) { found = { d: d, pair: run.slice(-2) }; break; }
      }
    });
    if (found) {
      var d = found.d, pair = found.pair;
      var extreme = d < 0
        ? Math.min.apply(null, sess.map(function (c) { return c.l; }))
        : Math.max.apply(null, sess.map(function (c) { return c.h; }));
      var ext = d < 0 ? lo - extreme : extreme - hi;
      o.direction = d; o.confirmDirection = d; o.confirmCount = 2;
      o.confirmedAt = pair[1].t + 60000;
      o.confirmationPrice = pyRound(pair[1].c, 2);
      o.confirmCandles = pair.map(function (c) {
        return { at: c.t, close: pyRound(c.c, 2),
                 bodyPct: pyRound(Math.abs(c.c - c.o) / Math.max(1e-9, c.h - c.l) * 100, 0) };
      });
      o.extremePrice = pyRound(extreme, 2);
      o.maxExtensionPts = pyRound(Math.max(0, ext), 2);
      o.currentExtensionPts = pyRound(d < 0 ? lo - px : px - hi, 2);
      o.extensionMultiple = rng ? pyRound(Math.max(0, ext) / rng, 2) : null;
      o.pointsTraveled = pyRound(Math.abs(px - pair[1].c), 2);
      o.targetMultipleReached = o.extensionMultiple >= 1 ? 1
        : o.extensionMultiple >= 0.5 ? 0.5 : null;
      (d < 0 ? o.downTargets : o.upTargets).forEach(function (t) {
        t.reached = d < 0 ? extreme <= t.price : extreme >= t.price;
      });
      o.confirmQuality = "Confirmation quality — bodies " +
        o.confirmCandles.map(function (c) { return c.bodyPct + "%"; }).join(" / ") +
        " of range (proxy candle scan)";
      var word = d < 0 ? "DOWN" : "UP";
      var when = fmtEt(o.confirmedAt) + " ET";
      if (o.extensionMultiple >= 1) {
        o.statusLabel = "ORB COMPLETE " + word + " — PLAYED OUT · DONE";
        o.phase = "complete"; o.inPlay = false;
        o.outcome = "1x extension reached (max " + pyStrDec(o.extensionMultiple, 2) + "x)";
        o.detail = "Confirmed " + word.toLowerCase() + " " + when +
          " (two healthy 1m candles, scaled proxy scan); 1x range extension reached — ORB play finished, don't chase it as an ORB trade.";
      } else {
        o.statusLabel = "ORB CONFIRMED " + word + " — IN PLAY";
        o.phase = "confirmed"; o.inPlay = true;
        o.outcome = "in play";
        o.detail = "Confirmed " + word.toLowerCase() + " " + when +
          " (two healthy 1m candles, scaled proxy scan); max extension " +
          pyStrDec(o.extensionMultiple, 2) + "x range so far.";
      }
    } else if (px < lo || px > hi) {
      var bd = px < lo ? -1 : 1;
      var cur = bd < 0 ? lo - px : px - hi;
      o.direction = bd; o.confirmCount = 0; o.inPlay = false; o.phase = "beyond";
      o.currentExtensionPts = pyRound(cur, 2);
      o.extensionMultiple = rng ? pyRound(Math.max(0, cur) / rng, 2) : null;
      o.statusLabel = bd < 0
        ? "ORB BEYOND LOW — confirmation missed/unconfirmed"
        : "ORB BEYOND HIGH — confirmation missed/unconfirmed";
      o.detail = "Price is sustained beyond the ORB line but no two consecutive healthy 1m candles printed in the proxy data — flagged honestly, not confirmed.";
    } else {
      o.direction = 0; o.confirmCount = 0; o.inPlay = false; o.phase = "testing";
      o.statusLabel = "ORB TESTING — inside opening range";
      o.detail = "Price inside the 9:30–9:45 range; no confirmed break yet.";
    }
    n.orb = o;
  }

  /* ---------- build_mag7 core ---------- */

  function buildMag7(data, quotes, nowMs, opts) {
    nowMs = nowOr(nowMs);
    opts = opts || {};
    var payload = payloadOf(data);
    var qmap = {};
    (quotes || []).forEach(function (q) { qmap[q.symbol] = q; });
    var prev = {};
    (((payload.mag7 || {}).names) || []).forEach(function (n) { prev[n.symbol] = n; });
    var settings = ((data && data.pnl) || {}).settings || {};
    var goal = opts.goal !== undefined ? opts.goal
      : (settings.goal !== undefined && settings.goal !== null ? settings.goal : 500);
    var cap = opts.cap !== undefined ? opts.cap
      : (settings.perTradeCap !== undefined && settings.perTradeCap !== null
          ? settings.perTradeCap : 100);
    var candlesBySymbol = opts.candlesBySymbol || {};
    var names = [];

    MAG7_NAMES.forEach(function (sym) {
      var q = qmap[sym];
      if (!q) return;
      var n = {
        symbol: sym, dec: 2, price: q.price, change: q.change,
        changePct: q.changePct, dayHigh: q.dayHigh, dayLow: q.dayLow,
        dayOpen: q.dayOpen, prevClose: q.prevClose, quoteAt: q.quoteAt,
        volume: q.volume !== undefined ? q.volume : null, proxyCoin: MAG7_PROXY[sym]
      };
      // Session candles: raw proxy (scaled here) unless preScaled/fallback.
      var rawSess = candlesBySymbol[sym] || q.sessionCandles || q.sess || null;
      var sess = [], preScaled = !!opts.preScaled, pressureRatio = 1;
      if (rawSess && rawSess.length) {
        var raw = candleObjs(rawSess);
        if (preScaled) {
          sess = raw;
          if (q.proxyPrice !== undefined) n.proxyPrice = q.proxyPrice;
          if (q.proxyBasisPct !== undefined) n.proxyBasisPct = q.proxyBasisPct;
        } else {
          var proxyPx = raw[raw.length - 1].c;
          var ratio = proxyPx ? q.price / proxyPx : 1.0;
          pressureRatio = ratio;
          n.proxyPrice = proxyPx ? pyRound(proxyPx, 2) : null;
          n.proxyBasisPct = proxyPx ? pyRound((proxyPx / q.price - 1) * 100, 3) : null;
          sess = raw.map(function (c) {
            return { t: c.t, o: c.o * ratio, h: c.h * ratio,
                     l: c.l * ratio, c: c.c * ratio, v: c.v };
          });
        }
      } else if (q.candles1m && q.candles1m.length) {
        sess = candleObjs(q.candles1m); // degraded fallback, already scaled, v=0
        if (q.proxyPrice !== undefined) n.proxyPrice = q.proxyPrice;
        if (q.proxyBasisPct !== undefined) n.proxyBasisPct = q.proxyBasisPct;
      } else if (q.candleError) {
        n.candleError = String(q.candleError).slice(0, 160);
      }

      if (sess.length) {
        var c5 = agg5(sess);
        n.candles1m = sess.slice(-90).map(function (c) {
          return [c.t, pyRound(c.o, 2), pyRound(c.h, 2), pyRound(c.l, 2), pyRound(c.c, 2), c.v || 0];
        });
        n.candles5m = c5.slice(-72).map(function (c) {
          return [c.t, pyRound(c.o, 2), pyRound(c.h, 2), pyRound(c.l, 2), pyRound(c.c, 2), c.v || 0];
        });
        var closes = sess.map(function (c) { return c.c; });
        var closes5 = c5.map(function (c) { return c.c; });
        function emaSeries(vals, k) {
          var kk = 2 / (k + 1), out = [], e = null;
          vals.forEach(function (v) {
            e = e === null ? v : v * kk + e * (1 - kk);
            out.push(pyRound(e, 2));
          });
          return out;
        }
        n.emaSeries9 = emaSeries(closes, 9).slice(-90);
        n.emaSeries21 = emaSeries(closes, 21).slice(-90);
        n.ema = {
          m1: [9, 21, 50].map(function (k) { return pyRound(emaLast(closes, k), 2); }),
          m5: [9, 21, 50].map(function (k) { return pyRound(emaLast(closes5, k), 2); })
        };
        var tv = 0, vv = 0;
        sess.forEach(function (c) { tv += ((c.h + c.l + c.c) / 3) * c.v; vv += c.v; });
        n.vwap = vv > 0 ? pyRound(tv / vv, 2) : null;
        n.vwapSide = n.vwap ? (q.price >= n.vwap ? "above VWAP" : "below VWAP") : null;
        var last14 = c5.slice(-14);
        var atr = last14.reduce(function (s, c) { return s + (c.h - c.l); }, 0) /
          Math.max(1, last14.length);
        n.atr5m = pyRound(atr, 2);
        n.sessionHigh = pyRound(Math.max.apply(null, sess.map(function (c) { return c.h; })), 2);
        n.sessionLow = pyRound(Math.min.apply(null, sess.map(function (c) { return c.l; })), 2);
        var past30 = sess.filter(function (c) { return c.t <= nowMs - 1800000; });
        n.mom30Pct = past30.length
          ? pyRound((q.price / past30[past30.length - 1].c - 1) * 100, 2) : null;
        magOrb(n, sess, nowMs);
        var zones = recomputeZones(n, sess, atr, 2, nowMs);
        zones.note = "Proxy-derived supply/demand (base + departure), scaled to underlying $ — uncalibrated proposal, grade forward.";

        // --- trend/scalp read (uncalibrated builder proposal) ---
        var px = q.price, score = 0, reasons = [];
        score += clamp(q.changePct * 12, -30, 30);
        reasons.push("Day " + fmtFixed(q.changePct, 2, true) + "% (Finnhub real-time)");
        var e5 = n.ema.m5;
        if (px > e5[0] && e5[0] > e5[1] && e5[1] > e5[2]) {
          score += 25; reasons.push("5m EMA bullish stack (price>9>21>50)");
        } else if (px < e5[0] && e5[0] < e5[1] && e5[1] < e5[2]) {
          score -= 25; reasons.push("5m EMA bearish stack (price<9<21<50)");
        } else {
          reasons.push("5m EMA mixed / transitioning");
        }
        if (n.vwap) {
          score += px >= n.vwap ? 15 : -15;
          reasons.push(n.vwapSide + " " + pyStrDec(n.vwap, 2));
        }
        var o = n.orb;
        if (o.direction) {
          score += (o.inPlay ? 20 : 8) * o.direction;
          reasons.push(o.statusLabel);
        }
        if (n.mom30Pct !== null && n.mom30Pct !== undefined) {
          score += clamp(n.mom30Pct * 20, -15, 15);
          reasons.push("30m momentum " + fmtFixed(n.mom30Pct, 2, true) + "% (proxy)");
        }
        var rel = (q.volume || {}).relVolume;
        if (rel) reasons.push("Rel volume " + rel + "x (Finnhub WS sampled prints)");
        score = clamp(pyRound(score, 0), -100, 100);
        n.score = score;
        n.grade = Math.abs(score) >= 55 ? "A" : Math.abs(score) >= 35 ? "B" : "C";
        var closed = sess.filter(function (c) { return c.t + 60000 <= nowMs; });
        var streakUp = 0, streakDn = 0;
        for (var j = closed.length - 1; j >= 0; j--) {
          if (closed[j].c > closed[j].o && streakDn === 0) streakUp += 1;
          else if (closed[j].c < closed[j].o && streakUp === 0) streakDn += 1;
          else break;
        }
        var triggerUp = !!((o.direction === 1 && o.inPlay) || streakUp >= 3);
        var triggerDn = !!((o.direction === -1 && o.inPlay) || streakDn >= 3);
        var sig;
        if (score >= 35 && triggerUp) sig = "LONG SCALP OK";
        else if (score >= 20) sig = "TREND LONG";
        else if (score <= -35 && triggerDn) sig = "SHORT SCALP OK";
        else if (score <= -20) sig = "TREND SHORT";
        else sig = "WAIT";
        n.signal = sig;
        n.regime = score >= 20 ? "TREND UP" : score <= -20 ? "TREND DOWN" : "MIXED";
        n.reasons = reasons;
        var d = score >= 0 ? 1 : -1;
        var nd = zones.nearestDemand, ns = zones.nearestSupply;
        var target, inv;
        if (d > 0) {
          target = (ns && ns.low > px) ? ns.low : pyRound(px + 1.5 * atr, 2);
          inv = (nd && nd.high < px) ? nd.high : pyRound(px - atr, 2);
        } else {
          target = (nd && nd.high < px) ? nd.high : pyRound(px - 1.5 * atr, 2);
          inv = (ns && ns.low > px) ? ns.low : pyRound(px + atr, 2);
        }
        n.target = pyRound(target, 2);
        n.invalidation = pyRound(inv, 2);
        n.targetNote = (d > 0 && ns && ns.low > px)
          ? "Nearest supply overhead caps target."
          : (d < 0 && nd && nd.high < px)
            ? "Nearest demand below is target."
            : "ATR-based target (no live zone in the way).";
        n.archetype = "MAG-7 options scalp read — pullback to zone, sweep/react, 0DTE slightly OTM " +
          (d > 0 ? "calls" : "puts") + "; paper/analysis only.";
        n.killConditions = ["regime flips against the read", "close through invalidation",
                            "supply/demand zone breaks against position",
                            "15:30 ET time-stop (placeholder, unconfirmed)"];
        n.options = {
          contract: "0DTE slightly OTM " + (d > 0 ? "calls" : "puts"),
          premiumTargetsPct: [25, 50],
          stopNote: "-50% premium OR 15:30 ET time-stop — placeholder, Fresh has not confirmed",
          riskCap: cap, dailyGoal: goal,
          underlyingMoveToTargetPct: pyRound(Math.abs(target - px) / px * 100, 2),
          note: "Tradier chain/Greeks live (hourly, age-labeled on the gamma card) — contract/premium sizing still manual; never estimated. Risk cap $" +
            Math.trunc(cap) + "/trade toward $" + Math.trunc(goal) +
            " goal; take +25% then +50% premium and repeat."
        };
        // --- countertrend bounce (against trend read) ---
        var bd = -d;
        var recent = sess.filter(function (c) { return c.t >= nowMs - 3600000; });
        if (!recent.length) recent = sess;
        var rec = recent.reduce(function (best, c) {
          if (!best) return c;
          return bd > 0 ? (c.l < best.l ? c : best) : (c.h > best.h ? c : best);
        }, null);
        var recExt = bd > 0 ? rec.l : rec.h;
        var off = pyRound((px - recExt) * bd, 2);
        var green = bd > 0 ? streakUp : streakDn;
        var watch = Math.max(0.75 * atr, px * 0.0015);
        var bstate;
        if (Math.abs(score) < 20) bstate = "NONE";
        else if (off >= watch && green >= 3) bstate = "ALERT";
        else if (off >= watch || green >= 2) bstate = "WATCH";
        else bstate = "NONE";
        var prevB = (prev[sym] || {}).bounce || {};
        if ((prevB.state === "ALERT" || prevB.state === "TRIGGERED") && off <= 0) bstate = "FAILED";
        var btgt = pyRound(px + bd * Math.max(atr, px * 0.002), 2);
        if (bd > 0 && ns && px < ns.low && ns.low < btgt) btgt = pyRound(ns.low, 2);
        if (bd < 0 && nd && px > nd.high && nd.high > btgt) btgt = pyRound(nd.high, 2);
        var binv = pyRound(recExt - bd * 0.25 * atr, 2);
        var blabel = {
          NONE: "No countertrend bounce",
          WATCH: "COUNTERTREND BOUNCE — WATCH",
          ALERT: "COUNTERTREND BOUNCE — ALERT",
          FAILED: "COUNTERTREND BOUNCE — FAILED"
        }[bstate];
        if (bd < 0) blabel = blabel.replace("BOUNCE", "DIP");
        n.bounce = {
          state: bstate, label: blabel, direction: bd,
          detail: pyStrDec(off, 2) + " pts off the " + (bd > 0 ? "low" : "high") +
            " (" + pyStrDec(recExt, 2) + "); " + green + " " +
            (bd > 0 ? "green" : "red") + " 1m closed candles; trend still " +
            n.regime + " — countertrend scalp only, small size, tight invalidation " +
            pyStrDec(binv, 2) + ", first target " + pyStrDec(btgt, 2) +
            ". Zone context on card.",
          offRecentExtremePts: off, recentExtreme: pyRound(recExt, 2),
          recentExtremeAt: rec.t, green1m: green, green5m: null,
          higherLow: false, lowerHigh: false, structureLevel: null,
          sweep: null, bos: null, vwap: n.vwap,
          vwapDistPts: n.vwap ? pyRound((px - n.vwap) * bd, 2) : null,
          vwapState: n.vwapSide || "", invalidation: binv, target: btgt,
          targetPts: pyRound(Math.abs(btgt - px), 2), sizeLabel: "small · 0DTE scalp",
          stateChangedAt: prevB.state !== bstate ? nowMs
            : (prevB.stateChangedAt !== undefined ? prevB.stateChangedAt : nowMs),
          asOf: nowMs,
          note: "Countertrend layer only — main read unchanged. Uncalibrated, proxy candles, analysis only."
        };
      } else {
        n.signal = "WAIT"; n.grade = "C"; n.score = 0; n.regime = "MIXED";
        n.reasons = ["Proxy candles unavailable — price/volume only, no read faked."];
        n.target = null; n.invalidation = null; n.killConditions = [];
        n.bounce = { state: "NONE", label: "No countertrend bounce",
                     detail: "Candles unavailable." };
        magOrb(n, [], nowMs);
      }
      // mag7_news fetch excluded: preserve previous list (fail-open in Python)
      n.news = (prev[sym] && prev[sym].news) || q.news || [];
      var rngPct = q.price ? (q.dayHigh - q.dayLow) / q.price * 100 : 0;
      var atrPct = q.price ? (n.atr5m || 0) / q.price * 100 : 0;
      var pos = q.dayHigh > q.dayLow
        ? (q.price - q.dayLow) / (q.dayHigh - q.dayLow) * 100 : 50;
      var volLabel = (rngPct >= 4 || atrPct >= 0.35) ? "HIGH"
        : rngPct >= 2 ? "MEDIUM" : "LOW";
      var relVol = (q.volume || {}).relVolume;
      n.risk = {
        volatility: volLabel, dayRangePct: pyRound(rngPct, 2),
        atr5mPct: pyRound(atrPct, 3), dayRangePositionPct: pyRound(pos, 0),
        relVolume: relVol === undefined ? null : relVol,
        read: volLabel + " volatility name today — day range " + fmtFixed(rngPct, 1) +
          "%, price at " + fmtFixed(pos, 0) + "% of day range; " +
          ((n.score || 0) >= 20 ? "risk-on lean"
            : (n.score || 0) <= -20 ? "risk-off lean" : "mixed / no lean") +
          ". Size down on HIGH, tight invalidation always."
      };
      /* Display-only order-flow pressure (2.0 test layer): xyz stock-perp
       * proxy candles scaled to underlying dollars + staggered proxy trades
       * when glue supplies them. Never votes or changes score/grade/signal. */
      try {
        var rawPressureTrades = ((opts.pressureTradesBySymbol || {})[sym] || [])
          .map(function (t) {
            return { side: t.side,
              px: +(t.px != null ? t.px : t.price) * pressureRatio,
              sz: +(t.sz != null ? t.sz : t.size),
              time: +(t.time != null ? t.time : t.t), tid: t.tid };
          });
        n.pressureTrades = rawPressureTrades;
        n.pressureChips = computePressure({
          symbol: sym, dec: 2, price: n.price, signal: n.signal,
          _pressureCandles: sess, pressureTrades: rawPressureTrades
        }, nowMs);
      } catch (e) {
        n.pressureChips = { status: "unavailable", events: [],
          reason: "pressure unavailable — detector error",
          method: "xyz stock-perp proxy" };
      }
      names.push(n);
    });

    var mag = names.filter(function (n) { return n.symbol !== "QQQ"; });
    var up = mag.filter(function (n) { return n.changePct > 0.05; }).length;
    var down = mag.filter(function (n) { return n.changePct < -0.05; }).length;
    var avg = mag.length
      ? pyRound(mag.reduce(function (s, n) { return s + n.changePct; }, 0) / mag.length, 2) : 0;
    var mom = mag.filter(function (n) {
      return n.mom30Pct !== null && n.mom30Pct !== undefined;
    }).map(function (n) { return n.mom30Pct; });
    var avgMom = mom.length
      ? pyRound(mom.reduce(function (s, v) { return s + v; }, 0) / mom.length, 2) : null;
    var rels = mag.map(function (n) { return (n.volume || {}).relVolume; })
      .filter(truthy); // Python: [r for r in rels if r] — 0 excluded
    var envScore = clamp(pyRound(
      (up - down) / Math.max(1, mag.length) * 45 + avg * 10 + (avgMom || 0) * 25, 0),
      -100, 100);
    var state = envScore >= 25 ? "RISK-ON — MAG-7 BID"
      : envScore <= -25 ? "RISK-OFF — MAG-7 OFFERED" : "MIXED — MAG-7 SPLIT";
    payload.mag7 = {
      asOf: nowMs, names: names,
      env: {
        score: envScore, state: state, up: up, down: down,
        flat: mag.length - up - down, avgPct: avg, avgMom30Pct: avgMom,
        avgRelVolume: rels.length
          ? pyRound(rels.reduce(function (s, v) { return s + v; }, 0) / rels.length, 2) : null,
        summary: "MAG-7 breadth " + up + " up / " + down + " down, avg " +
          fmtFixed(avg, 2, true) + "% on the day" +
          (avgMom !== null ? ", 30m momentum avg " + fmtFixed(avgMom, 2, true) + "%" : "") +
          ". Environment rewired to MAG-7 breadth/momentum in MAG 7 mode; " +
          "index environment unchanged in Index mode."
      },
      note: "Price/day H-L Finnhub real-time · volume Finnhub WS sampled prints · " +
        "candles/ORB/zones/bounce Hyperliquid xyz stock-perp proxy scaled to underlying $ " +
        "(Finnhub candles 403 free tier, tested Dec 14) · options chain/Greeks from Tradier hourly. " +
        "Uncalibrated builder read, paper/analysis only."
    };
    return payload.mag7;
  }

  /* ---------- build_session_clock ---------- */

  function buildSessionClock(data, nowMs) {
    nowMs = nowOr(nowMs);
    var payload = payloadOf(data);
    var p = etParts(nowMs);
    var mins = p.hour * 60 + p.minute;
    var windows = [
      [570, 585, "CAUTIOUS / SELECTIVE — ORB FORMING", "9:30-9:45", "ORB forming — watch pump-fakes, mark levels, avoid bad options pricing/spreads. No drastic move unless preplanned. Size 0-50% of plan max."],
      [585, 630, "ORB HUNT", "9:45-10:30", "Hunt only after two healthy confirmation candles; then follow volume/crowd. If unconfirmed, stay armed beyond 10:30 rather than forcing it. Size up to 100% of plan max."],
      [630, 660, "REACTION / COOL OFF", "10:30-11:00", "Possible mean-reversion/dead-cat bounce only at predefined levels, smaller. Then cooldown — no emotional chain trades. Size 50% of plan max."],
      [660, 690, "LATE-MORNING SELECTIVE", "11:00-11:30", "Do not kill a confirmed trend just because lunch is near; still require structure. Size 50-100% of plan max."],
      [690, 780, "EURO CLOSE / LUNCH — SIT HANDS", "11:30-1:00", "Sit on hands or A-only. Noon was the clearest chop pocket; boredom is not a setup. Size 0-50% of plan max."],
      [780, 810, "TURNAROUND WATCH", "1:00-1:30", "Hunt only if lunch faded/chopped down AND buyers reclaim structure: higher low, VWAP/EMA reclaim, pressure/breadth flip. Size 50-100% of plan max."],
      [810, 900, "SELECTIVE / PROTECT", "1:30-3:00", "Mostly mixed/chop in report cards. Protect gains; no make-back or boredom trades. Size 0-50% of plan max."],
      [900, 960, "POWER HOUR / MOC", "3:00-4:00", "Volume returns, but late day can be solid or chop-heavy. Confirmed hunt or protect; MOC only if planned, flat 3:55-3:56. Size 50-100% of plan max."],
      [960, 975, "CLOSE", "4:00-4:15", "Cash close — flatten scalp risk, 0DTE expiry mechanics dominate. Protect the day."]
    ];
    var cur = null, nxt = null;
    for (var ix = 0; ix < windows.length; ix++) {
      var w = windows[ix];
      if (w[0] <= mins && mins < w[1]) {
        cur = w;
        nxt = ix + 1 < windows.length ? windows[ix + 1] : null;
        break;
      }
      if (mins < w[0]) { nxt = w; break; }
    }
    if (!cur) {
      cur = mins < 570
        ? [0, 570, "PREMARKET", "before 9:30", "Premarket — plan the day, set risk/budget/cooldowns; 9:30-9:45 starts cautious/selective while the ORB forms."]
        : [975, 1440, "POSTMARKET", "after 4:15", "Session done — protect/review, grade the day, no new scalp risk."];
    }
    function at(m) { return etAtMinutes(nowMs, m); }
    var sb = (payload.session || {}).silverBullet;
    payload.sessionClock = {
      phase: cur[2], window: cur[3], detail: cur[4],
      startsAt: cur[0] ? at(cur[0]) : null,
      endsAt: cur[1] < 1440 ? at(cur[1]) : null,
      next: nxt ? { phase: nxt[2], window: nxt[3], at: at(nxt[0]) } : null,
      orbDrawn: mins >= 585, orbDrawnAt: at(585),
      silverBullet: sb === undefined ? null : sb,
      windows: windows.map(function (w) {
        return { phase: w[2], window: w[3], active: w === cur };
      }),
      asOf: nowMs,
      note: "Refined session map Dec 22; live confirmation and plan state override the clock. Silver Bullet (3-4, 10-11, 14-15 ET) secondary."
    };
    return payload.sessionClock;
  }



  /* Exact-CME ORB + environment components (ES/NQ, fresh exact only).
   * ORB range/confirmation/failure/extensions recomputed from exact 1m
   * candles with core's two-healthy-full-body rule (body >=60% range,
   * color match, body >=0.25x trailing ATR, full body beyond line;
   * failure = full-body through mid or 2 full bodies back inside;
   * complete = 1x extension). Regime score (EMA stacks/structure/
   * VWAP side/efficiency, core weights), VWAP bands, range/ATR, relVol
   * and tape pressure likewise from exact candles/tape. Signal/grade/
   * regime label untouched. Runs on the 1m live tick; exact inputs only
   * change at collector cadence, so score cannot flip faster than that.
   * External env inputs (macro/breadth/calendar/headlines) unchanged. */
  function exactOrbScan(bars, nowMs) {
    var orbBars = bars.filter(function (c) {
      var hm = hmEt(c.t); return hm >= "09:30" && hm < "09:45";
    });
    if (orbBars.length < 10) return null;
    var high = Math.max.apply(null, orbBars.map(function (c) { return c.h; }));
    var low = Math.min.apply(null, orbBars.map(function (c) { return c.l; }));
    var range = high - low, mid = (high + low) / 2;
    var markedAt = orbBars[0].t + 15 * 60000;
    var out = { high: high, low: low, mid: mid, range: range,
      markedAt: markedAt, phase: nowMs < markedAt ? "forming" : "armed",
      direction: 0, confirmCount: 0, confirmDirection: 0, confirmedAt: null,
      confirmationPrice: null, brokenLevel: null, completedAt: null,
      outcome: null, extremePrice: null, maxExtensionPts: null,
      retestCount: 0, confirmCandles: [], brokenDirection: 0,
      beyondStreak: 0, beyondSince: null, testNote: null, attempt: 0 };
    if (out.phase === "forming") return out;
    var phase = "armed", direction = 0, up = 0, down = 0, fail = 0, opp = 0;
    var pending = [], pendingDir = 0, beyondDir = 0, beyondStreak = 0;
    var beyondSince = null, extreme = null, maxExt = null;
    function healthy(c, dir, atr) {
      var body = Math.abs(c.c - c.o), rng = c.h - c.l;
      var pct = rng > 0 ? body / rng : 0;
      if (dir > 0 && c.c <= c.o) return null;
      if (dir < 0 && c.c >= c.o) return null;
      if (pct < 0.60) return null;
      if (atr && body < 0.25 * atr) return null;
      return { t: c.t, o: c.o, h: c.h, l: c.l, c: c.c,
               bodyPct: Math.round(pct * 100), bodyPts: body };
    }
    function confirm(c, dir) {
      out.attempt++; direction = dir; phase = "confirmed";
      out.confirmedAt = c.t + 60000; out.confirmationPrice = c.c;
      out.brokenLevel = dir > 0 ? high : low;
      out.completedAt = null; out.outcome = null;
      extreme = dir > 0 ? c.h : c.l;
      maxExt = dir > 0 ? c.h - high : low - c.l;
      fail = 0; opp = 0; out.retestCount = 0;
      out.confirmCandles = pending.slice(-2);
      pending = []; pendingDir = 0; out.testNote = null;
      if (maxExt >= range) {
        phase = "complete"; out.completedAt = out.confirmedAt;
        out.outcome = "completed " + (dir > 0 ? "up" : "down") +
          " — 1× range extension reached on the confirmation candle";
      }
    }
    bars.forEach(function (c, ci) {
      if (c.t < markedAt || c.t + 60000 > nowMs + 5000) return;
      var bodyLo = Math.min(c.o, c.c), bodyHi = Math.max(c.o, c.c);
      var above = bodyLo > high, below = bodyHi < low;
      var prior = bars.slice(Math.max(0, ci - 14), ci);
      var atr = prior.length >= 5
        ? prior.reduce(function (a, x) { return a + (x.h - x.l); }, 0) / prior.length
        : null;
      if (phase === "armed" || phase === "testing" || phase === "failed") {
        var testDir = above ? 1 : below ? -1 : 0;
        var closeDir = c.c > high ? 1 : c.c < low ? -1 : 0;
        if (closeDir !== 0 && closeDir === beyondDir) beyondStreak++;
        else if (closeDir !== 0) { beyondDir = closeDir; beyondStreak = 1; beyondSince = c.t; }
        else { beyondDir = 0; beyondStreak = 0; beyondSince = null; }
        if (testDir !== 0) {
          if (pendingDir !== 0 && pendingDir !== testDir) {
            up = 0; down = 0; pending = []; pendingDir = 0;
          }
          var chk = healthy(c, testDir, atr);
          if (chk) {
            var prevP = pending[pending.length - 1];
            if (prevP && c.t - prevP.t > 5 * 60000) { up = 0; down = 0; pending = []; }
            pendingDir = testDir;
            if (testDir > 0) { up++; down = 0; } else { down++; up = 0; }
            pending = pending.filter(function (x) { return x.t !== c.t; })
              .concat([chk]).slice(-2);
            out.testNote = null;
          } else {
            out.testNote = "weak/struggling candle beyond the line — not counted; two back-to-back healthy candles required";
            pending = []; pendingDir = testDir; up = 0; down = 0;
          }
        } else { up = 0; down = 0; pending = []; pendingDir = 0; out.testNote = null; }
        if (up >= 2) { confirm(c, 1); up = 0; down = 0; }
        else if (down >= 2) { confirm(c, -1); up = 0; down = 0; }
        else if (phase !== "failed") phase = testDir !== 0 ? "testing" : "armed";
        return;
      }
      if (phase === "confirmed") {
        var dir = direction;
        extreme = extreme === null ? (dir > 0 ? c.h : c.l)
          : dir > 0 ? Math.max(extreme, c.h) : Math.min(extreme, c.l);
        maxExt = dir > 0 ? extreme - high : low - extreme;
        if (maxExt >= range) {
          phase = "complete"; out.completedAt = c.t + 60000;
          out.outcome = "completed " + (dir > 0 ? "up" : "down") +
            " — 1× range extension reached";
          return;
        }
        if (dir > 0 && c.l <= high && c.c > high) out.retestCount++;
        if (dir < 0 && c.h >= low && c.c < low) out.retestCount++;
        var backInside = dir > 0 ? bodyHi < high : bodyLo > low;
        var throughMid = dir > 0 ? bodyHi < mid : bodyLo > mid;
        var oppBeyond = dir > 0 ? below : above;
        fail = backInside ? fail + 1 : 0;
        if (oppBeyond) {
          var chk2 = healthy(c, -dir, atr);
          if (chk2) {
            var prevP2 = pending[pending.length - 1];
            if (prevP2 && c.t - prevP2.t > 5 * 60000) { opp = 0; pending = []; }
            opp++; pendingDir = -dir;
            pending = pending.filter(function (x) { return x.t !== c.t; })
              .concat([chk2]).slice(-2);
            out.testNote = null;
          } else { opp = 0; pending = []; pendingDir = -dir; }
        } else {
          opp = 0;
          if (!backInside) { pending = []; pendingDir = 0; }
        }
        if (opp >= 2) { confirm(c, -dir); up = 0; down = 0; }
        else if (throughMid || fail >= 2) {
          phase = "failed"; out.completedAt = c.t + 60000;
          out.outcome = "failed " + (dir > 0 ? "up" : "down") + " — " +
            (throughMid ? "full-body close through the ORB mid"
                        : "two full-body candles back inside the range");
          up = 0; down = 0; pending = []; pendingDir = 0; fail = 0; opp = 0;
        }
        return;
      }
      if (phase === "complete") {
        var dir2 = direction;
        extreme = extreme === null ? (dir2 > 0 ? c.h : c.l)
          : dir2 > 0 ? Math.max(extreme, c.h) : Math.min(extreme, c.l);
        maxExt = dir2 > 0 ? extreme - high : low - extreme;
      }
    });
    out.phase = phase; out.direction = direction;
    out.extremePrice = extreme;
    out.maxExtensionPts = maxExt === null ? null : Math.round(maxExt * 100) / 100;
    out.confirmCount = (phase === "confirmed" || phase === "complete") ? 2
      : Math.min(1, Math.max(up, down, 0));
    out.confirmDirection = direction !== 0 && phase !== "failed" ? direction
      : up !== 0 ? 1 : down !== 0 ? -1 : pendingDir;
    out.brokenDirection = (phase === "testing" || phase === "armed" ||
      phase === "failed") && beyondStreak >= 2 ? beyondDir : 0;
    out.beyondStreak = beyondStreak; out.beyondSince = beyondSince;
    if (phase === "testing" || phase === "armed" || phase === "failed")
      out.confirmCandles = pending;
    return out;
  }

  function applyExactOrbEnv(i, nowMs) {
    nowMs = nowOr(nowMs);
    var exact = exactBounceInputs(i, nowMs);
    if (!exact) { if (i) i.envSource = "proxy"; return false; }
    var ex = exact.ex, px = exact.px, bars = exact.bars;
    var dec = i.symbol === "ES" ? 1 : 0;
    var closed = bars.filter(function (c) { return c.t + 60000 <= nowMs + 5000; });
    // --- ORB ---
    var scan = exactOrbScan(bars, nowMs);
    if (scan && i.orb) {
      var dir = scan.direction;
      var range = scan.range;
      var mkT = function (side) {
        return [0.5, 1, 1.5, 2].map(function (m) {
          return { multiple: m,
            price: pyRound(side > 0 ? scan.high + range * m
                                    : scan.low - range * m, dec),
            reached: dir === side && scan.maxExtensionPts !== null &&
              scan.maxExtensionPts >= range * m };
        });
      };
      var extMult = scan.maxExtensionPts !== null && range > 0
        ? pyRound(scan.maxExtensionPts / range, 2) : null;
      var status = scan.phase === "forming" ? "ORB FORMING — range building (exact CME)"
        : scan.phase === "armed" ? "ORB IN PLAY — levels marked, awaiting confirmation (exact CME)"
        : scan.phase === "testing" ? (scan.brokenDirection
            ? "ORB BROKEN " + (scan.brokenDirection > 0 ? "UP" : "DOWN") +
              " — healthy-pair confirmation pending (" + scan.confirmCount + "/2, exact CME)"
            : "ORB TESTING " + (scan.confirmDirection > 0 ? "UP" : "DOWN") +
              " — " + scan.confirmCount + " of 2 healthy candles, NOT confirmed (exact CME)")
        : scan.phase === "confirmed" ? "ORB CONFIRMED " + (dir > 0 ? "UP" : "DOWN") + " · IN PLAY (exact CME)"
        : scan.phase === "complete" ? "ORB COMPLETE " + (dir > 0 ? "UP" : "DOWN") + " — PLAYED OUT (exact CME)"
        : scan.phase === "failed" ? "ORB FAILED " + (dir > 0 ? "UP" : "DOWN") + " — DONE (exact CME)"
        : "ORB " + scan.phase.toUpperCase() + " (exact CME)";
      var liveWindow = i.orb.isCurrentSession && nowMs >= scan.markedAt;
      var voteWeight = liveWindow && (scan.phase === "confirmed" ||
        scan.phase === "testing" || scan.phase === "failed") ? 8 : 0;
      var voteScore = voteWeight === 0 ? 0
        : scan.phase === "confirmed" ? dir * 8
        : scan.phase === "testing" ? scan.confirmDirection * 3 : -dir * 4;
      Object.assign(i.orb, {
        high: pyRound(scan.high, dec), low: pyRound(scan.low, dec),
        mid: pyRound(scan.mid, dec), range: pyRound(range, dec),
        phase: scan.phase, statusLabel: status, state: status,
        detail: "Exact CME opening range via tastytrade DXLink. " +
          (scan.outcome || "Two healthy full-body 1m candles beyond a line confirm; weak/wick candles do not count."),
        direction: dir, confirmCount: scan.confirmCount,
        confirmDirection: scan.confirmDirection,
        confirmedAt: scan.confirmedAt,
        confirmationPrice: scan.confirmationPrice,
        brokenLevel: scan.brokenLevel, attempt: scan.attempt,
        completedAt: scan.completedAt, outcome: scan.outcome,
        extremePrice: scan.extremePrice,
        maxExtensionPts: scan.maxExtensionPts,
        currentExtensionPts: dir !== 0
          ? pyRound(dir > 0 ? px - scan.high : scan.low - px, dec) : null,
        extensionMultiple: extMult,
        targetMultipleReached: extMult === null ? 0
          : extMult >= 2 ? 2 : extMult >= 1.5 ? 1.5 : extMult >= 1 ? 1
          : extMult >= 0.5 ? 0.5 : 0,
        targetUpHalf: pyRound(scan.high + range * 0.5, dec),
        targetUp1: pyRound(scan.high + range, dec),
        targetDownHalf: pyRound(scan.low - range * 0.5, dec),
        targetDown1: pyRound(scan.low - range, dec),
        upTargets: mkT(1), downTargets: mkT(-1),
        distToHigh: pyRound(px - scan.high, dec),
        distToLow: pyRound(px - scan.low, dec),
        confirmCandles: scan.confirmCandles, testNote: scan.testNote,
        brokenDirection: scan.brokenDirection,
        beyondStreak: scan.beyondStreak, beyondSince: scan.beyondSince,
        inPlay: ["armed", "testing", "confirmed"].indexOf(scan.phase) >= 0,
        official: nowMs >= scan.markedAt, markedAt: scan.markedAt,
        voteWeight: voteWeight, voteScore: voteScore,
        vote: scan.phase === "complete" && liveWindow ? "sit"
          : voteScore > 0 ? "bullish" : voteScore < 0 ? "bearish" : "neutral",
        source: "exact-cme"
      });
    }
    // --- Regime score components (core weights, exact inputs) ---
    var closes = closed.map(function (c) { return c.c; });
    var c5 = agg5(closed), closes5 = c5.map(function (c) { return c.c; });
    function stackStr(vals) {
      if (!vals || vals.some(function (v) { return v == null; }))
        return "insufficient data";
      if (px > vals[0] && vals[0] > vals[1] && vals[1] > vals[2])
        return "bullish stack (price>9>21>50)";
      if (px < vals[0] && vals[0] < vals[1] && vals[1] < vals[2])
        return "bearish stack (price<9<21<50)";
      if (vals[0] > vals[1] && vals[1] > vals[2]) return "EMAs bullish, price pulled back";
      if (vals[0] < vals[1] && vals[1] < vals[2]) return "EMAs bearish, price bouncing";
      return "EMAs tangled";
    }
    var ema1 = closes.length >= 50
      ? [9, 21, 50].map(function (n) { return emaLast(closes, n); }) : null;
    var ema5 = closes5.length >= 20
      ? [9, 21, 50].map(function (n) { return emaLast(closes5, n); }) : null;
    var stack1m = stackStr(ema1), stack5m = stackStr(ema5);
    var swingsH = [], swingsL = [];
    for (var si = 2; si < c5.length - 2; si++) {
      var sc = c5[si];
      if (sc.h > c5[si-1].h && sc.h > c5[si-2].h &&
          sc.h >= c5[si+1].h && sc.h >= c5[si+2].h) swingsH.push(sc.h);
      if (sc.l < c5[si-1].l && sc.l < c5[si-2].l &&
          sc.l <= c5[si+1].l && sc.l <= c5[si+2].l) swingsL.push(sc.l);
    }
    var structScore = 0;
    if (swingsH.length >= 2 && swingsL.length >= 2) {
      var h1 = swingsH[swingsH.length-1], h0 = swingsH[swingsH.length-2];
      var l1 = swingsL[swingsL.length-1], l0 = swingsL[swingsL.length-2];
      if (h1 > h0 && l1 > l0) structScore = 1;
      else if (h1 < h0 && l1 < l0) structScore = -1;
    }
    var win = closed.slice(-60), efficiency = null;
    if (win.length >= 20) {
      var path = 0;
      for (var wi = 1; wi < win.length; wi++)
        path += Math.abs(win[wi].c - win[wi-1].c);
      var net = Math.abs(win[win.length-1].c - win[0].c);
      efficiency = path > 0 ? net / path : null;
    }
    var vwap = ex.sessionVwap;
    var dirOf = function (str) {
      return str.indexOf("bullish") === 0 ? 1
        : str.indexOf("bearish") === 0 ? -1
        : str.indexOf("EMAs bullish") >= 0 ? 0.5
        : str.indexOf("EMAs bearish") >= 0 ? -0.5 : 0;
    };
    var score = dirOf(stack5m) * 30 + dirOf(stack1m) * 20 + structScore * 25;
    if (vwap != null) score += (px > vwap ? 1 : -1) * 15;
    if (efficiency !== null && efficiency < 0.12) score *= 0.45;
    i.regimeScoreProxy = i.regimeScore;
    i.regimeScore = Math.max(-100, Math.min(100, Math.round(score)));
    i.regimeScoreSource = "exact-cme";
    // --- VWAP bands (exact) ---
    if (vwap != null && closed.length >= 10) {
      var pv = 0, vol = 0;
      closed.forEach(function (c) {
        var tp = (c.h + c.l + c.c) / 3;
        pv += c.v * (tp - vwap) * (tp - vwap); vol += c.v;
      });
      var sigma = vol > 0 ? Math.sqrt(pv / vol) : null;
      var dist = px - vwap;
      var z = sigma && sigma > 0 ? pyRound(dist / sigma, 2) : null;
      i.vwap = pyRound(vwap, dec);
      i.vwapSide = px >= vwap ? "above VWAP" : "below VWAP";
      i.vwapBands = Object.assign({}, i.vwapBands, {
        vwap: pyRound(vwap, dec), distPts: pyRound(dist, dec), z: z,
        upper1: sigma ? pyRound(vwap + sigma, dec) : null,
        lower1: sigma ? pyRound(vwap - sigma, dec) : null,
        upper2: sigma ? pyRound(vwap + 2 * sigma, dec) : null,
        lower2: sigma ? pyRound(vwap - 2 * sigma, dec) : null,
        stretch: z === null ? "VWAP bands unavailable (exact)"
          : Math.abs(z) >= 2 ? "stretched " + (z > 0 ? "above" : "below") + " exact VWAP (" + z + "σ)"
          : Math.abs(z) >= 1 ? "extended " + (z > 0 ? "above" : "below") + " exact VWAP (" + z + "σ)"
          : "near fair value vs exact VWAP (" + z + "σ)",
        translation: z === null ? "No exact band read."
          : Math.abs(z) >= 2 ? "Sit-on-hands for chasing here — price is 2σ from exact VWAP, mean-reversion risk is high."
          : Math.abs(z) >= 1 ? "Extended vs exact VWAP — scalp only on a pullback toward VWAP/1σ, smaller size."
          : "Fair-value zone vs exact VWAP — direction comes from regime + trigger.",
        source: "exact-cme"
      });
    }
    // --- Range/ATR (exact) ---
    if (c5.length >= 8 && i.rangeAtr) {
      var trs = [];
      for (var ti = Math.max(1, c5.length - 14); ti < c5.length; ti++) {
        var tc = c5[ti], tp2 = c5[ti-1];
        trs.push(Math.max(tc.h - tc.l, Math.abs(tc.h - tp2.c),
                          Math.abs(tc.l - tp2.c)));
      }
      var atr5m = pyRound(trs.reduce(function (a, b) { return a + b; }, 0) / trs.length, 2);
      var sessRange = pyRound(
        Math.max.apply(null, bars.map(function (c) { return c.h; })) -
        Math.min.apply(null, bars.map(function (c) { return c.l; })), dec);
      var et = etParts(nowMs);
      var minsToClose = Math.max(0, 960 - (et.hour * 60 + et.minute));
      var rth = et.hour * 60 + et.minute >= 570 && et.hour * 60 + et.minute < 960;
      var expRem = pyRound(atr5m * Math.sqrt(rth
        ? Math.max(1, minsToClose / 5) : 12), 2);
      i.rangeAtr = Object.assign({}, i.rangeAtr, {
        atr5m: atr5m, sessionRange: sessRange, expectedRemaining: expRem,
        source: "exact-cme",
        translation: (i.rangeAtr.translation || "") +
          " [exact CME ATR/range]"
      });
    }
    // --- Relative volume / climax (exact candles) ---
    if (i.flow && closed.length >= 30) {
      var recent = closed.slice(-15);
      var baseVols = closed.slice(-180, -15).map(function (c) { return c.v; })
        .filter(function (v) { return v > 0; }).sort(function (a, b) { return a - b; });
      var baseVol = baseVols.length ? baseVols[Math.floor(baseVols.length / 2)] : null;
      var recentVol = recent.reduce(function (a, c) { return a + c.v; }, 0) / recent.length;
      var relVol = baseVol ? pyRound(recentVol / baseVol, 2) : null;
      var lc = closed[closed.length - 1];
      var volMed = pressureMedian(closed.slice(-60).map(function (c) { return c.v; }));
      var climax = null;
      if (lc && volMed && lc.v > 3 * volMed && lc.h - lc.l > 0 &&
          Math.abs(lc.c - lc.o) / (lc.h - lc.l) < 0.4)
        climax = "volume climax with small body — possible exhaustion (exact CME)";
      i.flow = Object.assign({}, i.flow, {
        relVol: relVol, climax: climax, source: "exact-cme",
        relVolNote: relVol === null ? "relative volume unavailable (exact)"
          : relVol >= 1.8 ? "volume surge — participation is real (exact CME)"
          : relVol >= 1.2 ? "volume above baseline (exact CME)"
          : relVol <= 0.6 ? "thin volume — moves less trustworthy (exact CME)"
          : "volume near baseline (exact CME)"
      });
    }
    // --- Tape pressure gate (exact tape, core thresholds) ---
    if (exact.tape && i.pressure) {
      var tp3 = exact.tape;
      var priceChgPct = tp3.priceStart
        ? pyRound((tp3.priceEnd - tp3.priceStart) / tp3.priceStart * 100, 2)
        : null;
      var divergence = null;
      if (priceChgPct !== null && Math.abs(priceChgPct) >= 0.03) {
        if (priceChgPct > 0 && tp3.deltaPct < -15)
          divergence = "price rising but sellers are the aggressors — distribution into strength, don't chase longs (exact tape)";
        else if (priceChgPct < 0 && tp3.deltaPct > 15)
          divergence = "price falling but buyers are the aggressors — absorption, don't chase shorts (exact tape)";
      }
      i.pressure = {
        deltaPct: tp3.deltaPct, buyVol: tp3.buyVolume,
        sellVol: tp3.sellVolume, trades: tp3.tradeCount,
        windowMins: pyRound((tp3.windowSeconds || 0) / 60, 2),
        priceChangePct: priceChgPct, divergence: divergence,
        vote: divergence ? "sit" : tp3.deltaPct >= 20 ? "bullish"
          : tp3.deltaPct <= -20 ? "bearish" : "neutral",
        translation: divergence
          ? "Sit-on-hands / don't chase: " + divergence
          : tp3.deltaPct >= 20 ? "Bullish pressure: buyers lifting offers on exact CME tape — longs with regime/trigger confirmation supported."
          : tp3.deltaPct <= -20 ? "Bearish pressure: sellers hitting bids on exact CME tape — shorts with regime/trigger confirmation supported."
          : "Balanced exact-tape pressure — no flow edge; regime + location + trigger decide.",
        source: "exact-cme-tape"
      };
    }
    i.envSource = "exact-cme";
    i.envExactAgeMs = nowMs - ex.receivedAtMs;
    return true;
  }

  /* Exact-CME levels overlay (ES/NQ): when exact snapshot is fresh,
   * zones/levels/nearest/entry-zones/invalidation/target are recomputed
   * from exact CME candles/price/VWAP/ORB/extremes with the SAME
   * formulas/thresholds as core (stopPad ES3/NQ8, target ES10/NQ25,
   * ORB 0.5x/1x extension, entry-zone alignment/favored rules).
   * Signal/grade/regime are NOT touched (proxy engine until rewired+
   * graded). Stale/absent exact: no-op, proxy levels stay labeled proxy.
   * Proxy price ticks never move exact levels: inputs are exact only. */
  function applyExactLevels(i, nowMs) {
    nowMs = nowOr(nowMs);
    var exact = exactBounceInputs(i, nowMs);
    if (!exact) { if (i) i.levelsSource = i.levelsSource === "exact-cme" ? "proxy" : (i.levelsSource || "proxy"); return false; }
    var ex = exact.ex, px = exact.px, bars = exact.bars;
    var dec = i.symbol === "ES" ? 1 : 0;
    var P = i.symbol === "ES" ? { loc: 15, stopPad: 3, target: 10, roundStep: 25 }
                              : { loc: 40, stopPad: 8, target: 25, roundStep: 100 };
    var atr = ((i.rangeAtr || {}).atr5m) || (dec ? 10 : 50);
    // Zones from exact candles (same base+departure detector).
    var zones = recomputeZones({ price: px }, bars, atr, dec, nowMs);
    zones.source = "exact-cme";
    zones.note = "Exact CME supply/demand (base + departure, exact 1m/5m candles) — uncalibrated proposal, grade forward. Levels are exact CME prices.";
    i.zones = zones;
    // Levels from exact VWAP/ORB/extremes/prevClose/round.
    var levels = [];
    function addLevel(name, price) {
      if (price != null && isFinite(price))
        levels.push({ name: name, price: pyRound(price, dec),
          dist: pyRound(price - px, dec), source: "exact CME (tastytrade DXLink)" });
    }
    addLevel("VWAP", ex.sessionVwap);
    if (ex.orb) {
      addLevel("ORB high", ex.orb.high);
      addLevel("ORB mid", (ex.orb.high + ex.orb.low) / 2);
      addLevel("ORB low", ex.orb.low);
    }
    addLevel("Session high", Math.max.apply(null, bars.map(function (c) { return c.h; })));
    addLevel("Session low", Math.min.apply(null, bars.map(function (c) { return c.l; })));
    addLevel("Prior day close", ex.prevClose);
    var up = Math.ceil(px / P.roundStep) * P.roundStep;
    var dn = Math.floor(px / P.roundStep) * P.roundStep;
    addLevel("Round " + (up === px ? up + P.roundStep : up), up === px ? up + P.roundStep : up);
    addLevel("Round " + dn, dn);
    levels.sort(function (a, b) { return Math.abs(a.dist) - Math.abs(b.dist); });
    i.levels = levels;
    i.levelsSource = "exact-cme";
    var above = levels.filter(function (l) { return l.dist > 0; })
      .sort(function (a, b) { return a.dist - b.dist; });
    var below = levels.filter(function (l) { return l.dist < 0; })
      .sort(function (a, b) { return b.dist - a.dist; });
    i.nearestAbove = above[0] || null;
    i.nearestBelow = below[0] || null;
    var signal = i.signal || "";
    var dir = signal.indexOf("LONG") >= 0 ? 1 : signal.indexOf("SHORT") >= 0 ? -1 : 0;
    // Invalidation/target: same formulas, exact anchor/price/ORB.
    if (dir !== 0 && i.invalidation != null) {
      var anchor = dir > 0 ? i.nearestBelow : i.nearestAbove;
      if (anchor) i.invalidation = pyRound(anchor.price - dir * P.stopPad, dec);
      i.invalidationSource = "exact-cme";
      i.killConditions = (i.killConditions || []).map(function (k) {
        return k.replace(/invalidation [\d,]+(\.\d+)?/, "invalidation " + i.invalidation);
      });
    }
    if (dir !== 0 && i.target != null) {
      var tgt = px + dir * P.target, note = null;
      if (/ORB .*extension/.test(i.targetNote || "") && ex.orb) {
        var range = ex.orb.high - ex.orb.low;
        var exts = dir > 0 ? [ex.orb.high + 0.5 * range, ex.orb.high + range]
                           : [ex.orb.low - 0.5 * range, ex.orb.low - range];
        var nxt = exts.filter(function (t) { return dir > 0 ? t > px : t < px; })[0];
        if (nxt != null) { tgt = nxt; note = "ORB extension target from exact CME ORB (range " + pyRound(range, dec) + " pts)"; }
      }
      i.target = pyRound(tgt, dec);
      i.targetSource = "exact-cme";
      i.targetNote = (note || ("standard " + P.target + "pt scalp target from exact CME price")) +
        " · exact CME levels";
    }
    // Entry zones from exact levels (core alignment/favored rules).
    var sz = i.sizing || (i.sizing = {});
    var pointsToGoal = sz.pointsToGoal || 0;
    var scalpOk = signal === "LONG SCALP OK" || signal === "SHORT SCALP OK";
    var trendState = signal === "TREND LONG" || signal === "TREND SHORT";
    sz.entryZones = levels.map(function (l) {
      var dist = pyRound(l.price - px, dec);
      var side = Math.abs(dist) < 0.25 ? "at" : dist > 0 ? "above" : "below";
      var aligned = dir === 0 || (dir > 0 && side !== "above") || (dir < 0 && side !== "below");
      var goalPx = l.price + (dir >= 0 ? pointsToGoal : -pointsToGoal);
      var beyond = levels.filter(function (x) {
        return dir >= 0 ? x.price >= goalPx : x.price <= goalPx;
      }).sort(function (a, b) {
        return Math.abs(a.price - goalPx) - Math.abs(b.price - goalPx);
      })[0];
      return { name: l.name, price: l.price, distPts: dist, side: side,
        favored: false, source: "exact-cme",
        note: aligned ? (Math.abs(dist) <= P.loc ? "inside trigger zone"
          : Math.abs(dist) + " pts away — wait for price to come to it")
          : "against current direction — breakout level, not a pullback entry",
        longGoalPrice: pyRound(l.price + pointsToGoal, dec),
        shortGoalPrice: pyRound(l.price - pointsToGoal, dec),
        reachesLevel: beyond ? beyond.name + " " + beyond.price : null,
        _aligned: aligned };
    }).sort(function (a, b) {
      return Number(b._aligned) - Number(a._aligned) ||
        Math.abs(a.distPts) - Math.abs(b.distPts);
    }).slice(0, 6).map(function (z, ix) {
      var aligned = z._aligned; delete z._aligned;
      z.favored = ix === 0 && aligned && (scalpOk || trendState);
      return z;
    });
    // Sizing dollars from exact entry/invalidation/target (derived
    // recomputes again in-page; seed render needs it correct too).
    var fav = sz.entryZones.filter(function (z) { return z.favored; })[0];
    var entry = fav ? fav.price : px;
    var pv = sz.pointValuePerMicro || (i.symbol === "ES" ? 5 : 2);
    var plan = sz.planMicros || 1;
    if (i.invalidation != null)
      sz.riskDollars = pyRound(Math.abs(i.invalidation - entry) * plan * pv, 0);
    if (i.target != null)
      sz.rewardDollars = pyRound(Math.abs(i.target - entry) * plan * pv, 0);
    return true;
  }

  /* ---------- recompute_derived (sizing / entry-zone math) ---------- */

  function recomputeDerived(data, nowMs, anchors) {
    nowMs = nowOr(nowMs);
    anchors = anchors || {};
    var payload = payloadOf(data);
    var pnl = (data && data.pnl) || {};
    var settings = pnl.settings || {};
    var goal = settings.goal !== undefined && settings.goal !== null ? settings.goal : 500;
    var remaining = pnl.remaining !== undefined && pnl.remaining !== null
      ? pnl.remaining : goal;
    var cap = settings.perTradeCap !== undefined && settings.perTradeCap !== null
      ? settings.perTradeCap : 100;

    (payload.instruments || []).forEach(function (i) {
      var px = (i.levelsSource === "exact-cme" && i.exactCme &&
                i.exactCme.last != null) ? i.exactCme.last : i.price;
      var dec = i.symbol === "ES" ? 1 : 0;
      var signal = i.signal || "";
      var short = signal.indexOf("SHORT") >= 0;
      (i.levels || []).forEach(function (lv) { lv.dist = pyRound(lv.price - px, dec); });
      var above = (i.levels || []).filter(function (l) { return l.price > px; });
      var below = (i.levels || []).filter(function (l) { return l.price < px; });
      if (above.length) {
        i.nearestAbove = above.reduce(function (a, b) { return b.price < a.price ? b : a; });
      }
      if (below.length) {
        i.nearestBelow = below.reduce(function (a, b) { return b.price > a.price ? b : a; });
      }
      var sz = i.sizing || (i.sizing = {});
      var pv = sz.pointValuePerMicro || (i.symbol === "ES" ? 5 : 2);
      var band = GRADE_BAND[i.grade] || [1, 2];
      var zones = sz.entryZones || [];
      zones.forEach(function (z) {
        z.distPts = pyRound(z.price - px, dec);
        z.side = z.price > px ? "above" : "below";
      });
      var pullback = zones.filter(function (z) { return (z.price > px) === short; });
      if (!pullback.length) pullback = zones;
      var fav = pullback.length ? pullback.reduce(function (a, b) {
        return Math.abs(b.price - px) < Math.abs(a.price - px) ? b : a;
      }) : null;
      zones.forEach(function (z) { z.favored = z === fav; });
      var entry = fav ? fav.price : px;
      var riskPts = i.invalidation ? Math.abs(i.invalidation - entry) : 0;
      var maxByCap = riskPts ? Math.floor(cap / (riskPts * pv)) : band[1];
      var plan = Math.max(1, Math.min(band[1], maxByCap || 1, sz.planMicros || band[0]));
      if (maxByCap >= band[0]) {
        plan = (sz.planMicros || 0) >= band[0]
          ? Math.max(band[0], Math.min(plan, band[1])) : plan;
      }
      sz.dailyGoal = goal;
      sz.pointValuePerMicro = pv;
      sz.planMicros = plan;
      sz.plannedRange = [maxByCap < band[0] ? Math.min(plan, band[0]) : band[0], band[1]];
      sz.dollarsPerPoint = plan * pv;
      sz.pointsToGoal = plan ? pyRound(remaining / (plan * pv), 1) : null;
      sz.riskDollars = pyRound(riskPts * plan * pv, 0);
      sz.rewardDollars = i.target
        ? pyRound(Math.abs(entry - i.target) * plan * pv, 0) : null;
      sz.maxMicrosByCap = maxByCap;
      sz.perTradeCap = cap;
      if (sz.rewardDollars !== null && sz.rewardDollars !== undefined) {
        sz.rewardGoalPct = pyRound(sz.rewardDollars / goal * 100, 0);
        sz.tradesAtTargetToGoal = sz.rewardDollars
          ? Math.max(1, pyRound(goal / sz.rewardDollars, 0)) : null;
      }
      sz.goalPriceLong = pyRound(px + remaining / (plan * pv), dec);
      sz.goalPriceShort = pyRound(px - remaining / (plan * pv), dec);
      (sz.paths || []).forEach(function (pth) {
        var dpp = pth.micros * pv;
        pth.dollarsPerPoint = dpp;
        pth.pointsOneTrade = pyRound(remaining / dpp, 2);
        pth.pointsPerTradeTwo = pyRound(remaining / dpp / 2, 2);
        pth.pointsPerTradeThree = pyRound(remaining / dpp / 3, 2);
      });
      i.targetPassed = !!(i.target &&
        ((short && px <= i.target) ||
         (!short && px >= i.target && signal.indexOf("LONG") >= 0)));
      if (i.targetPassed) {
        sz.waitGuidance = "Target already reached/passed on " +
          (i.levelsSource === "exact-cme" ? "exact CME price" : "the proxy") +
          " — this plan is played out. " +
          "Wait for a fresh engine setup; don't chase the move already made.";
        sz.recommendedNow = 0;
      } else if (fav && signal !== "NO TRADE" && signal !== "WAIT") {
        sz.waitGuidance = "WAIT for the pullback — best place to place it is " + fav.name +
          " " + fmtThousands(fav.price, dec) + " (" + pyStrDec(Math.abs(fav.distPts), dec) +
          " pts " + (fav.distPts > 0 ? "above" : "below") + "); " +
          "planned " + plan + " micros only when a trigger confirms there. " +
          "Chasing mid-range risks the goal for a worse entry.";
      }
      // Futures anchor passed in. Server seed estimate is Tradier-anchored
      // (live SPY/QQQ × futures/ETF ratio); carry it forward by proxy move
      // since the seed print only. Legacy path: delayed anchor + proxy move.
      var anch = anchors[i.symbol];
      if (anch) {
        var anchPx = Array.isArray(anch) ? anch[0] : anch.price;
        var anchAt = Array.isArray(anch) ? anch[1] : anch.at;
        if (anchPx !== undefined && anchPx !== null &&
            anchAt !== undefined && anchAt !== null) {
          i.futuresAnchor = anchPx;
          i.futuresAnchorAt = anchAt;
          i.basis = pyRound(px - anchPx, dec);
          if (!Array.isArray(anch) && anch.method === "tastytrade-exact" &&
              anch.estimate != null) {
            /* Exact CME print: fixed anchor, never carried by proxy drift. */
            i.futuresEstimate = anch.estimate;
            i.futuresShift = pyRound(anch.estimate - anch.proxyPrice, dec);
            i.basisEstimate = i.futuresShift;
            if (anch.uncertainty) i.futuresUncertainty = anch.uncertainty;
            if (anch.note) i.futuresEstimateNote = anch.note;
          } else if (!Array.isArray(anch) && anch.estimate != null &&
              anch.proxyPrice != null) {
            i.futuresEstimate = pyRound(anch.estimate + (px - anch.proxyPrice), dec);
            i.futuresShift = pyRound(i.futuresEstimate - px, dec);
            i.basisEstimate = i.futuresShift;
            if (anch.uncertainty) i.futuresUncertainty = anch.uncertainty;
            if (anch.note) i.futuresEstimateNote = anch.note;
          } else {
          var candles = i.candles1m || [];
          var past = candles.filter(function (c) {
            return (Array.isArray(c) ? c[0] : c.t) <= anchAt;
          });
          if (past.length) { // anchor + proxy move since anchor time
            var lastPast = past[past.length - 1];
            var pastClose = Array.isArray(lastPast) ? lastPast[4] : lastPast.c;
            i.futuresEstimate = pyRound(anchPx + (px - pastClose), dec);
            i.futuresShift = pyRound(i.futuresEstimate - px, dec);
            var ageMin = (nowMs - anchAt) / 60000;
            i.futuresUncertainty = ageMin <= 15
              ? "±a few pts" : "±10+ pts — anchor stale, treat as rough zone only";
            i.futuresEstimateNote = "delayed anchor + proxy move since anchor time; basis assumed constant — estimate, not a CME print";
          }
          }
        }
      }
      sz.goalNote = "$" + goal + " goal: " + plan + " micros = $" + (plan * pv) + "/pt · " +
        pyStrDec(sz.pointsToGoal, 1) + " pts = goal in one trade " +
        "(grade " + (i.grade || "—") + " band " + band[0] + "–" + band[1] +
        " micros, cap $" + cap + "/trade allows " + maxByCap +
        " at this invalidation distance).";
    });
    return data;
  }

  /* ---- Order-flow pressure chips (Fresh Dec 21 2026, Whale Pivot-inspired) ----
   * Display-only 2.0 test layer. It never votes and never changes signal,
   * grade, gate, or sizing. ES/NQ inputs are Hyperliquid xyz proxy candles
   * (with volume) plus, when the live tape is available, recent proxy trades
   * carrying aggressor side (B = buyer-initiated, A = seller-initiated).
   * BTC uses the real Hyperliquid BTC perp tape; MAG-7 uses xyz stock-perp
   * proxy candles/trades scaled to underlying dollars. ES/NQ/MAG pressure is
   * a proxy, not CME/underlying footprint/order flow. When trade-side
   * coverage is thin, minute buy/sell volume is estimated from candle volume
   * and body location and the method is labeled candle-delta proxy.
   * Events expire after 15 minutes. Thresholds are normalized to the
   * instrument's own rolling minute-volume baseline, never fixed contracts. */
  function pressureMedian(vals) {
    var a = (vals || []).filter(function (v) { return isFinite(v) && v > 0; })
      .sort(function (x, y) { return x - y; });
    if (!a.length) return null;
    var m = Math.floor(a.length / 2);
    return a.length % 2 ? a[m] : (a[m - 1] + a[m]) / 2;
  }

  /* Exact CME tape pressure (display-only): collector aggregates every
   * tastytrade DXLink Trade in its ~45s window, side inferred by quote
   * rule vs prevailing bid/ask (tick-rule fallback). Top-of-book+trades
   * only — NOT depth/footprint, no exchange aggressor flag. Used only
   * when the tape window is fresh (<=4 min old at render, covering
   * collector cadence + Pages lag + 15s poll); otherwise the proxy
   * detectors below run and stay labeled proxy. No vote/grade/size. */
  var EXACT_TAPE_FRESH_MS = 4 * 60000;
  function computeExactPressure(inst, nowMs) {
    nowMs = nowOr(nowMs);
    var ex = inst && inst.exactCme, tape = ex && ex.tape;
    if (!tape || !tape.windowEndMs) return null;
    var ageMs = nowMs - tape.windowEndMs;
    if (ageMs < -30000 || ageMs > EXACT_TAPE_FRESH_MS) return null;
    if (!(tape.tradeCount >= 10) || tape.deltaPct == null) return null;
    var dec = typeof inst.dec === "number" ? inst.dec
      : (inst.symbol === "ES" ? 1 : 0);
    var ageLabel = ageMs < 90000 ? Math.max(0, Math.round(ageMs / 1000)) + "s old"
      : Math.round(ageMs / 60000) + "m old";
    var method = "exact CME tape · " + Math.round(tape.windowSeconds || 0) +
      "s window · " + (tape.quoteRulePct == null ? "?" : tape.quoteRulePct) +
      "% quote-rule · " + ageLabel + " · inferred aggressor, not footprint";
    var events = [];
    function add(type, label, direction, level, detail, strength) {
      events.push({ type: type, label: label, direction: direction,
        at: tape.windowEndMs,
        level: level == null || !isFinite(level) ? null : pyRound(level, dec),
        detail: detail, strength: strength == null ? null
          : Math.round(strength * 100) / 100,
        ageMins: Math.max(0, Math.round(ageMs / 6000) / 10),
        expiresAt: tape.windowEndMs + 15 * 60000, method: method });
    }
    var flip = tape.deltaFlip || {};
    if (flip.candidate) {
      var fd = flip.toDeltaPct > 0 ? 1 : -1;
      add("delta_flip", fd > 0 ? "DELTA FLIP +" : "DELTA FLIP −", fd,
        tape.priceEnd,
        "exact tape halves: delta " + flip.fromDeltaPct + "% → " +
          flip.toDeltaPct + "% (classified vol, uncalibrated)",
        Math.abs(flip.toDeltaPct) / 100);
    }
    var abs = tape.absorption || {};
    if (abs.candidate) {
      var aggDir = tape.delta > 0 ? 1 : -1;
      add("absorption",
        aggDir > 0 ? "ABSORPTION · buyers absorbed"
                   : "ABSORPTION · sellers absorbed",
        -aggDir, tape.priceEnd,
        "exact tape " + (tape.relVolumeRate == null ? "?" : tape.relVolumeRate) +
          "× baseline vol rate, delta " + tape.deltaPct + "%, only " +
          abs.favorableProgressPts + " pts favorable progress (uncalibrated)",
        tape.relVolumeRate);
    }
    // Stacked imbalance approximation from trade-at-price levels: three
    // adjacent traded tick levels each >=3:1 one-sided. Trades only —
    // no resting depth, so this is not a footprint imbalance.
    var tick = 0.25, byPrice = {};
    (tape.volumeByPrice || []).forEach(function (l) {
      byPrice[Math.round(l.price / tick)] = l;
    });
    var stacked = null;
    Object.keys(byPrice).forEach(function (k) {
      k = +k;
      [1, -1].forEach(function (dir) {
        var trio = [byPrice[k], byPrice[k + 1], byPrice[k + 2]];
        if (trio.some(function (x) { return !x; })) return;
        var ok = trio.every(function (x) {
          var dom = dir > 0 ? x.buy : x.sell;
          var other = dir > 0 ? x.sell : x.buy;
          return x.total >= 0.02 * tape.totalVolume &&
            dom >= 3 * Math.max(other, 1e-9);
        });
        if (!ok) return;
        var total = trio.reduce(function (sum, x) { return sum + x.total; }, 0);
        if (!stacked || total > stacked.total)
          stacked = { dir: dir, level: (k + 1) * tick, total: total };
      });
    });
    if (stacked) add("stacked_imbalance", "STACKED IMBALANCE ×3",
      stacked.dir, stacked.level,
      "3 adjacent exact trade-at-price levels ≥3:1 " +
        (stacked.dir > 0 ? "buy" : "sell") +
        " dominance (trades only, not depth)",
      tape.totalVolume ? stacked.total / tape.totalVolume : null);
    var big = (tape.largestPrints || [])[0];
    if (big && tape.baselineMinuteVolume &&
        big.size >= 0.25 * tape.baselineMinuteVolume &&
        (big.side === "buy" || big.side === "sell")) {
      var wd = big.side === "buy" ? 1 : -1;
      add(wd > 0 ? "whale_buyer" : "whale_seller",
        wd > 0 ? "🐋 WHALE BUYER" : "🐋 WHALE SELLER", wd, big.price,
        "largest exact print " + big.size + " contracts (" +
          Math.round(100 * big.size / tape.baselineMinuteVolume) +
          "% of baseline minute volume, " + big.method + "-rule side)",
        big.size / tape.baselineMinuteVolume);
    }
    return { status: "ok", source: "exact-cme-tape", method: method,
      asOf: tape.windowEndMs, ageMs: ageMs,
      coverageMins: Math.round((tape.windowSeconds || 0) / 6) / 10,
      baselineMinuteVolume: tape.baselineMinuteVolume || null,
      tape: { tradeCount: tape.tradeCount, totalVolume: tape.totalVolume,
        buyVolume: tape.buyVolume, sellVolume: tape.sellVolume,
        unknownVolume: tape.unknownVolume, delta: tape.delta,
        deltaPct: tape.deltaPct, quoteRulePct: tape.quoteRulePct,
        windowSeconds: tape.windowSeconds },
      events: events.slice(0, 4),
      note: "Display-only exact CME tape pressure (inferred aggressor). " +
        "No vote/grade/size effect; core pressure vote stays proxy." };
  }
  function computePressure(inst, nowMs) {
    nowMs = nowOr(nowMs);
    inst = inst || {};
    if (inst.symbol === "ES" || inst.symbol === "NQ") {
      var exact = computeExactPressure(inst, nowMs);
      if (exact) return exact;  // fresh exact tape; else proxy below
    }
    var symbol = inst.symbol || "";
    var isBtc = symbol === "BTC";
    var isMag = MAG7_NAMES.indexOf(symbol) >= 0;
    var dec = typeof inst.dec === "number" ? inst.dec : (symbol === "ES" ? 1 : 0);
    var staleLimitMs = (symbol === "ES" || symbol === "NQ") ? 3 * 60000 : 5 * 60000;
    var rawCandles = inst._pressureCandles || inst.candles1m || [];
    var candles = candleObjs(rawCandles).filter(function (c) {
      return isFinite(c.t) && isFinite(c.c) && c.t <= nowMs;
    }).sort(function (a, b) { return a.t - b.t; });
    // De-dupe by minute, keeping the last copy.
    var byT = {};
    candles.forEach(function (c) { byT[c.t] = c; });
    candles = Object.keys(byT).map(function (k) { return byT[k]; })
      .sort(function (a, b) { return a.t - b.t; });
    var closed = candles.filter(function (c) { return c.t + 60000 <= nowMs + 5000; });
    if (!closed.length && candles.length) closed = candles.slice(-1);
    var trades = (inst.pressureTrades || inst._pressureTrades || []).map(function (t) {
      return { side: t.side, px: +(t.px != null ? t.px : t.price),
               sz: +(t.sz != null ? t.sz : t.size), time: +(t.time != null ? t.time : t.t) };
    }).filter(function (t) {
      return (t.side === "B" || t.side === "A") && isFinite(t.px) &&
        isFinite(t.sz) && t.sz > 0 && isFinite(t.time) && t.time <= nowMs + 5000;
    }).sort(function (a, b) { return a.time - b.time; });
    var latestCandleAt = candles.length ? candles[candles.length - 1].t + 60000 : null;
    var latestTradeAt = trades.length ? trades[trades.length - 1].time : null;
    var latestAt = Math.max(latestCandleAt || 0, latestTradeAt || 0) || null;
    var volCandles = closed.filter(function (c) { return c.v > 0; });
    var baseline = pressureMedian(closed.slice(-75, -15).map(function (c) { return c.v; })) ||
      pressureMedian(closed.slice(0, -15).map(function (c) { return c.v; })) ||
      pressureMedian(volCandles.map(function (c) { return c.v; }));
    var rangeBaseline = pressureMedian(closed.slice(-60).map(function (c) { return c.h - c.l; }));
    var tradeSpanMins = trades.length >= 2
      ? (trades[trades.length - 1].time - trades[0].time) / 60000 : 0;
    var freshTrades = trades.filter(function (t) { return t.time >= nowMs - 15 * 60000; });
    var useTrades = freshTrades.length >= 20 && tradeSpanMins >= 2;
    var method = useTrades
      ? (isBtc ? "Hyperliquid perp trades · aggressor side"
        : isMag ? "xyz stock-perp proxy trades · aggressor side"
        : "proxy trades · aggressor side")
      : (isBtc ? "Hyperliquid perp candle-volume/delta"
        : isMag ? "xyz stock-perp candle-volume/delta proxy"
        : "candle-volume/delta proxy");
    var base = { status: "unavailable", method: method, asOf: latestAt,
      coverageMins: Math.round(tradeSpanMins * 10) / 10,
      baselineMinuteVolume: baseline == null ? null : Math.round(baseline * 1000) / 1000,
      events: [], note: isBtc
        ? "Display-only Hyperliquid BTC perp pressure. No vote/grade/size effect."
        : isMag ? "Display-only xyz stock-perp proxy pressure; not underlying footprint. No vote/grade/size effect."
        : "Display-only proxy pressure; not CME footprint. No vote/grade/size effect." };
    if (!closed.length || !baseline) {
      base.reason = isBtc
        ? "pressure unavailable — no usable Hyperliquid perp candle volume"
        : "pressure unavailable — no usable proxy candle volume";
      return base;
    }
    if (!latestAt || nowMs - latestAt > staleLimitMs) {
      base.status = "stale";
      base.reason = isBtc
        ? "pressure stale — latest Hyperliquid perp pressure data is over 5 min old"
        : isMag ? "pressure stale — latest xyz proxy pressure data is over 5 min old"
        : "pressure stale — latest proxy pressure data is over 3 min old";
      return base;
    }
    base.status = "ok";

    // Minute buy/sell buckets. Trade buckets use aggressor side directly.
    // Candle fallback allocates volume by close location inside the range.
    var buckets = {};
    function bucket(t) {
      var k = Math.floor(t / 60000) * 60000;
      if (!buckets[k]) buckets[k] = { t: k, buy: 0, sell: 0, total: 0,
        pxVol: 0, level: null, candle: null };
      return buckets[k];
    }
    closed.forEach(function (c) { bucket(c.t).candle = c; });
    if (useTrades) {
      trades.forEach(function (t) {
        var b = bucket(t.time);
        if (t.side === "B") b.buy += t.sz; else b.sell += t.sz;
        b.total += t.sz; b.pxVol += t.px * t.sz;
      });
    } else {
      closed.forEach(function (c) {
        if (!(c.v > 0)) return;
        var b = bucket(c.t), range = Math.max(1e-9, c.h - c.l);
        var buyFrac = clamp(0.5 + 0.5 * ((c.c - c.o) / range), 0.05, 0.95);
        b.buy = c.v * buyFrac; b.sell = c.v * (1 - buyFrac); b.total = c.v;
        b.pxVol = c.c * c.v;
      });
    }
    var mins = Object.keys(buckets).map(function (k) { return buckets[k]; })
      .filter(function (b) { return b.total > 0 && b.t + 60000 <= nowMs + 5000; })
      .sort(function (a, b) { return a.t - b.t; });
    mins.forEach(function (b) {
      b.delta = b.buy - b.sell;
      b.share = b.total ? b.delta / b.total : 0;
      b.level = b.total ? b.pxVol / b.total : (b.candle ? b.candle.c : null);
      b.relVol = baseline ? b.total / baseline : null;
    });
    var recent = mins.filter(function (b) { return b.t >= nowMs - 15 * 60000; });
    var events = [];
    function addEvent(type, label, direction, at, level, detail, strength) {
      if (!at || at < nowMs - 15 * 60000 || at > nowMs + 5000) return;
      events.push({ type: type, label: label, direction: direction, at: at,
        level: level == null || !isFinite(level) ? null : pyRound(level, dec),
        detail: detail, strength: strength == null ? null : Math.round(strength * 100) / 100,
        ageMins: Math.max(0, Math.round((nowMs - at) / 6000) / 10),
        expiresAt: at + 15 * 60000, method: method });
    }

    // WHALE BUYER/SELLER: strongest directional minute in the window at
    // >=3x the rolling baseline with at least 65% one-sided share.
    var whale = null;
    recent.forEach(function (b) {
      if (b.relVol >= 3 && Math.abs(b.share) >= 0.3 &&
          (!whale || b.relVol > whale.relVol)) whale = b;
    });
    if (whale) {
      var wd = whale.delta >= 0 ? 1 : -1;
      addEvent(wd > 0 ? "whale_buyer" : "whale_seller",
        wd > 0 ? "🐋 WHALE BUYER" : "🐋 WHALE SELLER", wd, whale.t + 60000,
        whale.level,
        Math.round(whale.relVol * 10) / 10 + "× baseline minute volume · " +
          Math.round(Math.abs(whale.share) * 100) + "% delta share",
        whale.relVol);
    }

    // STACKED IMBALANCE x3. With trades: three adjacent price buckets in the
    // last 5 minutes, each >=3:1 one-sided. Candle fallback: three straight
    // minutes each >=3:1 estimated one-sided.
    var stacked = null;
    if (useTrades) {
      var refPx = isFinite(inst.price) ? inst.price
        : (closed.length ? closed[closed.length - 1].c : 0);
      var width = symbol === "NQ" ? 5 : symbol === "ES" ? 1
        : isBtc ? 25 : Math.max(0.05, Math.abs(refPx) * 0.001);
      var levels = {};
      freshTrades.filter(function (t) { return t.time >= nowMs - 5 * 60000; })
        .forEach(function (t) {
          var k = Math.floor(t.px / width);
          if (!levels[k]) levels[k] = { k: k, buy: 0, sell: 0, total: 0, last: 0 };
          if (t.side === "B") levels[k].buy += t.sz; else levels[k].sell += t.sz;
          levels[k].total += t.sz; levels[k].last = Math.max(levels[k].last, t.time);
        });
      Object.keys(levels).map(function (k) { return levels[k]; })
        .sort(function (a, b) { return a.k - b.k; }).forEach(function (l) {
          [1, -1].forEach(function (dir) {
            var trio = [levels[l.k], levels[l.k + 1], levels[l.k + 2]];
            if (trio.some(function (x) { return !x; })) return;
            var ok = trio.every(function (x) {
              var dom = dir > 0 ? x.buy : x.sell, other = dir > 0 ? x.sell : x.buy;
              return x.total >= 0.15 * baseline && dom >= 3 * Math.max(other, 1e-9);
            });
            if (!ok) return;
            var total = trio.reduce(function (s, x) { return s + x.total; }, 0);
            var cand = { dir: dir, at: Math.max.apply(null, trio.map(function (x) { return x.last; })),
              level: (l.k + 1.5) * width, total: total };
            if (!stacked || cand.total > stacked.total) stacked = cand;
          });
        });
      if (stacked) addEvent("stacked_imbalance", "STACKED IMBALANCE ×3",
        stacked.dir, stacked.at, stacked.level,
        (isBtc ? "3 adjacent Hyperliquid perp price levels ≥3:1 "
          : isMag ? "3 adjacent xyz proxy price levels ≥3:1 "
          : "3 adjacent proxy price levels ≥3:1 ") + (stacked.dir > 0 ? "buy" : "sell") +
          " dominance", stacked.total / baseline);
    } else {
      for (var si = 2; si < recent.length; si++) {
        var trioM = recent.slice(si - 2, si + 1);
        [1, -1].forEach(function (dir) {
          var ok = trioM.every(function (b) {
            return b.total >= 0.75 * baseline && dir * b.share >= 0.5;
          });
          if (ok) stacked = { dir: dir, at: trioM[2].t + 60000,
            level: trioM[2].level,
            total: trioM.reduce(function (s, b) { return s + b.total; }, 0) };
        });
      }
      if (stacked) addEvent("stacked_imbalance", "STACKED IMBALANCE ×3",
        stacked.dir, stacked.at, stacked.level,
        "3 straight proxy minutes ≥3:1 estimated " +
          (stacked.dir > 0 ? "buy" : "sell") + " dominance",
        stacked.total / (3 * baseline));
    }

    // DELTA FLIP: latest 3-minute delta reverses the prior 3 minutes, both
    // sides meaningful, and the flip minute closes in the new direction.
    for (var fi = 5; fi < mins.length; fi++) {
      var prior = mins.slice(fi - 5, fi - 2), latest3 = mins.slice(fi - 2, fi + 1);
      var sum = function (arr, key) {
        return arr.reduce(function (s, b) { return s + b[key]; }, 0);
      };
      var pDelta = sum(prior, "delta"), pTotal = sum(prior, "total");
      var lDelta = sum(latest3, "delta"), lTotal = sum(latest3, "total");
      var flipCandle = latest3[2].candle;
      if (!pTotal || !lTotal || !flipCandle) continue;
      var dirF = lDelta > 0 ? 1 : -1;
      if (pDelta * lDelta < 0 && Math.abs(pDelta / pTotal) >= 0.2 &&
          Math.abs(lDelta / lTotal) >= 0.2 && lTotal >= 1.5 * baseline &&
          dirF * (flipCandle.c - flipCandle.o) > 0) {
        // Keep only the newest flip in the 15-minute window.
        events = events.filter(function (e) { return e.type !== "delta_flip"; });
        addEvent("delta_flip", dirF > 0 ? "DELTA FLIP +" : "DELTA FLIP −",
          dirF, latest3[2].t + 60000, latest3[2].level,
          isBtc ? "3m Hyperliquid perp delta reversed prior 3m and candle closed confirming"
            : "3m proxy delta reversed prior 3m and candle closed confirming",
          Math.abs(lDelta / lTotal));
      }
    }

    // ABSORPTION: heavy 5-minute flow, strong delta share, little net price
    // progress. Direction is the side doing the absorbing (opposite the
    // aggressors being absorbed).
    for (var ai = 4; ai < mins.length; ai++) {
      var win = mins.slice(ai - 4, ai + 1);
      if (win[4].t - win[0].t > 6 * 60000) continue;
      var wTotal = win.reduce(function (s, b) { return s + b.total; }, 0);
      var wDelta = win.reduce(function (s, b) { return s + b.delta; }, 0);
      var firstC = win[0].candle, lastC = win[4].candle;
      if (!firstC || !lastC || !rangeBaseline) continue;
      var progress = Math.abs(lastC.c - firstC.o);
      if (wTotal >= 10 * baseline && Math.abs(wDelta / wTotal) >= 0.35 &&
          progress <= 0.35 * rangeBaseline) {
        var aggDir = wDelta > 0 ? 1 : -1;
        events = events.filter(function (e) { return e.type !== "absorption"; });
        addEvent("absorption",
          aggDir > 0 ? "ABSORPTION · buyers absorbed" : "ABSORPTION · sellers absorbed",
          -aggDir, win[4].t + 60000, lastC.c,
          (isBtc || isMag ? "heavy 5m flow, only $" + pyRound(progress, dec) +
              " net progress"
            : "heavy 5m proxy flow, only " + pyRound(progress, dec) +
              " pts net progress"), wTotal / (5 * baseline));
      }
    }

    events.sort(function (a, b) { return b.at - a.at; });
    base.events = events.slice(0, 4);
    base.coverageMins = useTrades ? Math.round(tradeSpanMins * 10) / 10
      : Math.min(15, recent.length);
    return base;
  }

  /* ---- Market Vision 2.0 tags (Fresh Dec 20 2026) ----
   * Display/sizing guidance only, from the Dec 17-18 replay journal:
   * SPONSORED = votesAgree>=3 + env-aligned>=15 + relVol>=1.2
   *   (backtest: 11/15 hits, +0.75R avg; >=3 because live env has more
   *   weighted reads than replay — exact-3 would punish stronger agreement;
   *   identical subset on backtest data).
   * PUMP-FAKE RISK = votesAgree<=1 AND (CHOP regime OR against VWAP side)
   *   (backtest: 40 eps, 32.5% hits, captures 15/20 pump fakes).
   * 1.0 = none of this rendered. Tags never change engine numbers; the
   * render layer shows capped grade / halved size vs original. */
  function computeTags(inst, env, nowMs) {
    nowMs = nowOr(nowMs);
    var sig = (inst && inst.signal) || "";
    var dir = /LONG/.test(sig) ? 1 : /SHORT/.test(sig) ? -1 : 0;
    var reads = (env && env.reads) || [];
    var agree = 0, against = 0;
    reads.forEach(function (r) {
      if (!(r.weight > 0)) return;
      if ((dir > 0 && r.vote === "bullish") || (dir < 0 && r.vote === "bearish")) agree++;
      else if ((dir > 0 && r.vote === "bearish") || (dir < 0 && r.vote === "bullish")) against++;
    });
    var envScore = env && typeof env.score === "number" ? env.score : null;
    var envAligned = dir !== 0 && envScore !== null ? dir * envScore : null;
    var relVol = inst && inst.flow && typeof inst.flow.relVol === "number" ? inst.flow.relVol : null;
    var regime = (inst && inst.regime) || null;
    var chop = !!regime && /CHOP/.test(regime);
    var vwapZ = inst && inst.vwapBands && typeof inst.vwapBands.z === "number" ? inst.vwapBands.z : null;
    var vwapZAligned = dir !== 0 && vwapZ !== null ? Math.round(dir * vwapZ * 100) / 100 : null;
    var againstVwap = vwapZAligned !== null && vwapZAligned < 0;
    var readAlign = function (id) {
      var r = reads.filter(function (x) { return x.id === id; })[0];
      if (!r || dir === 0) return null;
      if (r.vote === "neutral" || r.vote === "sit") return "neutral";
      return ((dir > 0 && r.vote === "bullish") || (dir < 0 && r.vote === "bearish")) ? "aligned" : "against";
    };
    var et = etParts(nowMs);
    var etMins = et.hour * 60 + et.minute;
    var timeLane = etMins < 570 ? "premarket" : etMins < 720 ? "morning"
      : etMins < 780 ? "lunch" : etMins < 960 ? "afternoon" : "after-hours";
    var px = inst && typeof inst.price === "number" ? inst.price : null;
    var riskPts = px !== null && inst.invalidation != null ? Math.abs(px - inst.invalidation) : null;
    var targetPts = px !== null && inst.target != null ? Math.abs(inst.target - px) : null;
    var riskLtTarget = riskPts !== null && targetPts !== null ? riskPts < targetPts : null;
    var sponsored = dir !== 0 && agree >= 3 && envAligned !== null && envAligned >= 15
      && relVol !== null && relVol >= 1.2;
    var pumpReasons = [];
    if (dir !== 0 && agree <= 1) {
      if (chop) pumpReasons.push("CHOP regime");
      if (againstVwap) pumpReasons.push("against VWAP (z " + vwapZAligned + ")");
    }
    var pumpFake = pumpReasons.length > 0;
    var pressure = inst && inst.pressureChips ? inst.pressureChips
      : computePressure(inst, nowMs);
    if (pressure && pressure.events) pressure = Object.assign({}, pressure, {
      events: pressure.events.map(function (e) {
        return Object.assign({}, e, { aligned: dir === 0 ? null
          : e.direction === dir ? true : e.direction === -dir ? false : null });
      })});
    return {
      dir: dir, votesAgree: agree, votesAgainst: against,
      envScore: envScore, envAligned: envAligned, relVol: relVol,
      regime: regime, chop: chop, vwapZ: vwapZ, vwapZAligned: vwapZAligned,
      againstVwap: againstVwap, timeLane: timeLane,
      copperGold: readAlign("coppergold"), macro: readAlign("macro"),
      riskPts: riskPts === null ? null : Math.round(riskPts * 100) / 100,
      targetPts: targetPts === null ? null : Math.round(targetPts * 100) / 100,
      riskLtTarget: riskLtTarget,
      sponsored: sponsored, pumpFake: pumpFake, pumpReasons: pumpReasons,
      pressure: pressure,
      cappedGrade: pumpFake && inst && inst.grade ? "C" : (inst ? inst.grade : null),
      sizeFactor: pumpFake ? 0.5 : 1
    };
  }

  /* Exact shadow read: collector-computed exact-candle shadow signal
   * (mirror of core thresholds, pre-environment, ungraded) compared
   * with the live proxy signal. Display/archive only: never affects
   * signal/grade/sizing/alerts. Stale/absent exact -> null. */
  function exactShadowRead(i, nowMs) {
    nowMs = nowOr(nowMs);
    if (!i || (i.symbol !== "ES" && i.symbol !== "NQ")) return null;
    var ex = i.exactCme;
    if (!ex || !ex.receivedAtMs || nowMs - ex.receivedAtMs > 7 * 60000)
      return null;
    var sh = ex.shadow;
    if (!sh || sh.state !== "OK") return null;
    var liveDir = /LONG/.test(i.signal || "") ? 1
      : /SHORT/.test(i.signal || "") ? -1 : 0;
    var agree = sh.direction === liveDir ? "agree"
      : sh.direction === 0 || liveDir === 0 ? "one-sided" : "DISAGREE";
    return Object.assign({}, sh, {
      agree: agree, liveSignal: i.signal || null,
      liveGrade: i.grade || null, liveRegime: i.regime || null,
      exactAgeMs: nowMs - ex.receivedAtMs });
  }


  /* Approaching-area warnings + Key Level Watch (display-only).
   * Collector computes classification/archive from exact CME candles,
   * profile, tape, cumDelta, overnight/prior levels. Here we only
   * freshness-gate and enrich evidence with bounce/pressure context.
   * Stale exact -> null (stand down, never proxy-estimated).
   * No vote/grade/gate/sizing effect. */
  function exactAreaWarnings(i, nowMs) {
    nowMs = nowOr(nowMs);
    if (!i || (i.symbol !== "ES" && i.symbol !== "NQ")) return null;
    var ex = i.exactCme;
    if (!ex || !ex.receivedAtMs || nowMs - ex.receivedAtMs > 7 * 60000)
      return null;
    var warnings = (ex.areaWarnings || []).filter(function (w) {
      return !w.expiresAtMs || w.expiresAtMs >= nowMs;
    }).map(function (w) {
      var evidence = (w.evidence || []).slice();
      if (i.bounce && i.bounce.state && i.bounce.state !== "NONE")
        evidence.push("countertrend bounce layer: " + i.bounce.state +
          (i.bounce.source === "exact-cme" ? " (exact CME)" : " (proxy)"));
      var pr = i.pressureChips;
      if (pr && pr.source === "exact-cme-tape" && pr.events && pr.events.length)
        evidence.push("exact pressure: " + pr.events.map(function (e) {
          return e.label; }).join(", "));
      return Object.assign({}, w, { evidence: evidence,
        exactAgeMs: nowMs - ex.receivedAtMs });
    });
    return { warnings: warnings, exactAgeMs: nowMs - ex.receivedAtMs,
      source: "exact-cme-area-warnings", uncalibrated: true };
  }
  function exactKeyLevels(i, nowMs) {
    nowMs = nowOr(nowMs);
    if (!i || (i.symbol !== "ES" && i.symbol !== "NQ")) return null;
    var ex = i.exactCme;
    if (!ex || !ex.receivedAtMs || nowMs - ex.receivedAtMs > 7 * 60000)
      return null;
    if (!ex.keyLevels) return null;
    return Object.assign({}, ex.keyLevels, {
      overnight: ex.overnight || null,
      exactAgeMs: nowMs - ex.receivedAtMs });
  }


  /* ---- Attack Map node-warning tag (Fresh Dec 30 2026, shadow only) ----
   * One line on the ES/NQ signal card: AT NODE / INTO WALL / MIDDLE /
   * CLEAR RUNWAY vs the same Attack Map zones (Hyperliquid xyz 5m proxy,
   * ~11d, levels shown futures-shifted by the render layer). Warning
   * context only: NO vote/grade/sizing/confluence effect, never a second
   * Location vote (Carlos rule: map plans, meter judges, confirmation
   * triggers). Thresholds are uncalibrated priors, graded by tag in the
   * Report Card before any promotion. BTC skipped in v1. */
  var NODE_CFG = {
    ES: { bucket: 2, round: 25, minRange: 12 },
    NQ: { bucket: 8, round: 100, minRange: 45 }
  };
  function nodeMed(a) {
    if (!a.length) return null;
    var s = a.slice().sort(function (x, y) { return x - y; }), m = s.length >> 1;
    return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
  }
  function nodeEt(t) {
    var p = etParts(t);
    return { date: p.year + "-" + String(p.month).padStart(2, "0") + "-" +
      String(p.day).padStart(2, "0"), mins: p.hour * 60 + p.minute };
  }
  function nodeTouchStats(candles, level, tol) {
    var touches = 0, rej = 0, acc = 0, reactions = [];
    for (var i = 1; i < candles.length - 2; i++) {
      var prev = candles[i - 1], c = candles[i];
      if (Math.abs(prev.c - level) <= tol) continue;
      if (c.l > level + tol || c.h < level - tol) continue;
      var fromAbove = prev.c > level;
      touches++;
      var win = candles.slice(i, Math.min(candles.length, i + 13));
      var beyond = win.filter(function (w) {
        return fromAbove ? w.c < level - tol : w.c > level + tol; }).length;
      var fav = fromAbove
        ? Math.max.apply(null, win.map(function (w) { return w.h; })) - level
        : level - Math.min.apply(null, win.map(function (w) { return w.l; }));
      if (beyond >= 2) acc++;
      else { rej++; if (fav > 0) reactions.push(fav); }
      i += 6;
    }
    return { touches: touches, rej: rej, acc: acc,
      median: nodeMed(reactions), n: reactions.length };
  }
  /* Port of Trading Plan amBuild core (levels/merge/classify/touch stats;
   * no sizing/goal/alerts). candles: 5m proxy {t,o,h,l,c,v}, ~11 days. */
  function buildNodeZones(candles, sym, nowMs) {
    var cfg = NODE_CFG[sym];
    if (!cfg || !candles || candles.length < 50) return null;
    nowMs = nowOr(nowMs);
    var price = candles[candles.length - 1].c;
    var today = nodeEt(nowMs).date;
    var tagged = candles.map(function (c) {
      var e = nodeEt(c.t);
      return { t: c.t, o: c.o, h: c.h, l: c.l, c: c.c, v: c.v || 0,
        date: e.date, mins: e.mins };
    });
    var byDay = {};
    tagged.filter(function (c) { return c.mins >= 570 && c.mins < 960; })
      .forEach(function (c) { (byDay[c.date] = byDay[c.date] || []).push(c); });
    var days = Object.keys(byDay).sort();
    var doneDays = days.filter(function (d) {
      return d < today && byDay[d].length >= 60; });
    var ranges = doneDays.map(function (d) {
      var cs = byDay[d];
      return Math.max.apply(null, cs.map(function (c) { return c.h; })) -
        Math.min.apply(null, cs.map(function (c) { return c.l; }));
    }).filter(function (r) { return r >= cfg.minRange; });
    var medRange = nodeMed(ranges);
    var todayCs = byDay[today] || [];
    var priorCs = doneDays.length ? byDay[doneDays[doneDays.length - 1]] : [];
    var atr = nodeMed(tagged.slice(-60).map(function (c) { return c.h - c.l; })) || cfg.bucket;
    var tol = Math.max(cfg.bucket * 1.25, atr * 0.9);
    var levels = [];
    function add(name, px, kind) {
      if (isFinite(px) && px > 0) levels.push({ name: name, price: px, kind: kind });
    }
    if (priorCs.length) {
      add("Prior day high", Math.max.apply(null, priorCs.map(function (c) { return c.h; })), "level");
      add("Prior day low", Math.min.apply(null, priorCs.map(function (c) { return c.l; })), "level");
      add("Prior day close", priorCs[priorCs.length - 1].c, "level");
    }
    var lastDone = doneDays.length ? doneDays[doneDays.length - 1] : null;
    var on = tagged.filter(function (c) {
      return (c.date === today && c.mins < 570) ||
        (lastDone && c.date === lastDone && c.mins >= 1080); });
    if (on.length) {
      add("Overnight high", Math.max.apply(null, on.map(function (c) { return c.h; })), "level");
      add("Overnight low", Math.min.apply(null, on.map(function (c) { return c.l; })), "level");
    }
    if (todayCs.length) {
      add("Today high", Math.max.apply(null, todayCs.map(function (c) { return c.h; })), "level");
      add("Today low", Math.min.apply(null, todayCs.map(function (c) { return c.l; })), "level");
      var pv = 0, vv = 0;
      todayCs.forEach(function (c) { pv += (c.h + c.l + c.c) / 3 * c.v; vv += c.v; });
      if (vv > 0) add("VWAP (today)", pv / vv, "magnet");
      var orb = todayCs.filter(function (c) { return c.mins >= 570 && c.mins < 585; });
      if (orb.length >= 2) {
        add("ORB high", Math.max.apply(null, orb.map(function (c) { return c.h; })), "level");
        add("ORB low", Math.min.apply(null, orb.map(function (c) { return c.l; })), "level");
      }
    }
    var profCs = [];
    doneDays.slice(-3).forEach(function (d) { profCs = profCs.concat(byDay[d]); });
    if (profCs.length > 100) {
      var buckets = {}, tot = 0;
      profCs.forEach(function (c) {
        var b = Math.round(((c.h + c.l + c.c) / 3) / cfg.bucket) * cfg.bucket;
        buckets[b] = (buckets[b] || 0) + c.v; tot += c.v;
      });
      var sorted = Object.keys(buckets).map(function (p) { return [+p, buckets[p]]; })
        .sort(function (a, b) { return a[0] - b[0]; });
      var poc = sorted.reduce(function (a, b) { return b[1] > a[1] ? b : a; });
      add("POC (3-session)", poc[0], "magnet");
      var loI = sorted.findIndex(function (b) { return b[0] === poc[0]; });
      var hiI = loI, accV = poc[1];
      while (accV < tot * 0.7 && (loI > 0 || hiI < sorted.length - 1)) {
        var up = hiI < sorted.length - 1 ? sorted[hiI + 1][1] : -1;
        var dn = loI > 0 ? sorted[loI - 1][1] : -1;
        if (up >= dn) { hiI++; accV += up; } else { loI--; accV += dn; }
      }
      add("Value area high", sorted[hiI][0], "magnet");
      add("Value area low", sorted[loI][0], "magnet");
      var medV = nodeMed(sorted.map(function (s) { return s[1]; }));
      sorted.forEach(function (sv, i) {
        var p = sv[0], v = sv[1];
        var l = sorted[i - 1] ? sorted[i - 1][1] : 0;
        var r = sorted[i + 1] ? sorted[i + 1][1] : 0;
        if (v > medV * 2.2 && v >= l && v >= r && Math.abs(p - poc[0]) > cfg.bucket * 2)
          add("High-volume node", p, "magnet");
        if (v < medV * 0.35 && v <= l && v <= r) add("Low-volume node", p, "caution");
      });
    }
    var sw = profCs.length ? profCs : tagged.slice(-400);
    for (var si = 3; si < sw.length - 3; si++) {
      var win7 = sw.slice(si - 3, si + 4);
      if (sw[si].h >= Math.max.apply(null, win7.map(function (x) { return x.h; })))
        add("Swing high", sw[si].h, "swing");
      if (sw[si].l <= Math.min.apply(null, win7.map(function (x) { return x.l; })))
        add("Swing low", sw[si].l, "swing");
    }
    add("Round " + Math.ceil(price / cfg.round) * cfg.round,
      Math.ceil(price / cfg.round) * cfg.round, "level");
    add("Round " + Math.floor(price / cfg.round) * cfg.round,
      Math.floor(price / cfg.round) * cfg.round, "level");
    var kindRank = { magnet: 3, caution: 2, level: 1, swing: 0 };
    levels.sort(function (a, b) { return a.price - b.price; });
    var merged = [];
    levels.forEach(function (l) {
      var m = merged[merged.length - 1];
      if (m && Math.abs(l.price - m.price) <= tol) {
        if (m.names.indexOf(l.name) < 0) m.names.push(l.name);
        if (kindRank[l.kind] > kindRank[m.kind]) m.kind = l.kind;
        m.price = (m.price + l.price) / 2;
      } else merged.push({ price: l.price, kind: l.kind, names: [l.name] });
    });
    var cap = medRange ? medRange * 0.75 : Infinity;
    var inRange = merged.filter(function (l) { return Math.abs(l.price - price) <= cap; });
    if (inRange.length < 4 && medRange) {
      cap = medRange;
      inRange = merged.filter(function (l) { return Math.abs(l.price - price) <= cap; });
    }
    var zones = inRange
      .sort(function (a, b) { return Math.abs(a.price - price) - Math.abs(b.price - price); })
      .slice(0, 24)
      .map(function (l) {
        var st = nodeTouchStats(tagged, l.price, tol);
        var side = l.price < price - tol ? "below" : l.price > price + tol ? "above" : "at";
        var accRate = st.touches ? st.acc / st.touches : 0;
        var cls, dir;
        if (l.kind === "magnet") { cls = "magnet"; dir = side === "above" ? -1 : 1; }
        else if (st.touches >= 3 && accRate > 0.6) {
          cls = "caution"; dir = side === "above" ? 1 : -1; }
        else if (side === "below") { cls = "long"; dir = 1; }
        else if (side === "above") { cls = "short"; dir = -1; }
        else { cls = "caution"; dir = 0; }
        if (l.kind === "caution" && cls !== "caution") cls = "caution";
        return { price: l.price, kind: l.kind, names: l.names, side: side,
          cls: cls, dir: dir, dist: l.price - price,
          touches: st.touches, rej: st.rej, acc: st.acc,
          median: st.median, n: st.n, accRate: accRate };
      })
      .sort(function (a, b) { return Math.abs(a.dist) - Math.abs(b.dist); })
      .slice(0, 10)
      .sort(function (a, b) { return b.price - a.price; });
    return { sym: sym, price: price, tol: tol, medRange: medRange,
      rangeN: ranges.length, zones: zones, sessions: doneDays.length,
      at: nowMs, source: "attack-map proxy 5m zones (11d)" };
  }
  /* Tag thresholds (uncalibrated priors):
   * atBand = zone tol (ES ~2.5 / NQ ~10 pts); INTO WALL = node ahead
   * closer than the signal target (no room); MIDDLE = nearest node
   * beyond max(3*tol, 12% of median session range); CLEAR RUNWAY =
   * accepted through a node behind within max(2.5*tol, 8% median range),
   * next node at/beyond target distance. */
  function nodeTagFor(o) {
    if (!o || !o.dir || o.price == null || !o.zones || !o.zones.length) return null;
    var dir = o.dir, price = o.price;
    var tol = o.tol || (o.sym === "NQ" ? 10 : 2.5);
    var medRange = o.medRange || (o.sym === "NQ" ? 250 : 44);
    // At-node band capped: volatile tol must not widen "at" indefinitely.
    var band = Math.min(tol, Math.max(o.sym === "NQ" ? 10 : 2.5, medRange * 0.05));
    var targetPts = o.target != null ? Math.abs(o.target - price)
      : medRange * 0.25;
    var fmtP = o.fmtPrice || function (v) { return Math.round(v).toLocaleString(); };
    var fmtD = function (v) { return Math.round(Math.abs(v) * 10) / 10; };
    var ahead = null, behind = null, nearest = null;
    o.zones.forEach(function (z) {
      var d = (z.price - price) * dir; // >0 ahead, <0 behind
      if (!nearest || Math.abs(z.price - price) < Math.abs(nearest.price - price))
        nearest = z;
      if (d > tol && (!ahead || d < (ahead.price - price) * dir)) ahead = z;
      if (d < -tol && (!behind || d > (behind.price - price) * dir)) behind = z;
    });
    var aheadDist = ahead ? Math.abs(ahead.price - price) : null;
    var behindDist = behind ? Math.abs(behind.price - price) : null;
    var nearestDist = nearest ? Math.abs(nearest.price - price) : null;
    var dirWord = dir > 0 ? "Long" : "Short";
    var sideWord = dir > 0 ? "support" : "resistance";
    var wallWord = dir > 0 ? "supply" : "demand";
    var overWord = dir > 0 ? "overhead" : "underneath";
    var base = { shadow: true, ahead: ahead, behind: behind,
      nearest: nearest, aheadDist: aheadDist, behindDist: behindDist,
      nearestDist: nearestDist, targetPts: targetPts, tol: tol,
      medRange: medRange };
    function mk(tag, label, text, node, dist) {
      return Object.assign({}, base, { tag: tag, label: label, text: text,
        node: node || null, nodePrice: node ? node.price : null,
        nodeNames: node ? node.names : [], distPts: dist });
    }
    // AT NODE: price inside the band of a node on the entry side
    // (support for a long / resistance for a short), or at a magnet.
    var atZone = null;
    o.zones.forEach(function (z) {
      if (Math.abs(z.price - price) <= band &&
          (!atZone || Math.abs(z.price - price) < Math.abs(atZone.price - price)))
        atZone = z;
    });
    if (atZone) return mk("AT_NODE", "AT NODE",
      dirWord + " at " + (atZone.cls === "magnet" ? "magnet node " : sideWord + " node ") +
      fmtP(atZone.price) + " — planned level, invalidation " +
      (dir > 0 ? "below" : "above"), atZone, Math.abs(atZone.price - price));
    // INTO WALL: node ahead closer than target — no room.
    if (ahead && aheadDist < targetPts) return mk("INTO_WALL", "INTO WALL",
      dirWord + " into " + wallWord + " node " + fmtP(ahead.price) + ", " +
      fmtD(aheadDist) + " pts " + overWord + " — no room (target " +
      fmtD(targetPts) + " pts)", ahead, aheadDist);
    // CLEAR RUNWAY: node behind recently accepted through, next node
    // at/beyond target distance.
    if (behind && behindDist <= Math.max(2.5 * tol, medRange * 0.08) &&
        (aheadDist === null || aheadDist >= targetPts))
      return mk("CLEAR_RUNWAY", "CLEAR RUNWAY",
        "Accepted through node " + fmtP(behind.price) + (ahead
          ? ", next node " + fmtP(ahead.price) + " (" + fmtD(aheadDist) + " pts)"
          : ", no node inside the action window"), behind, behindDist);
    // MIDDLE: nothing to lean on.
    var middleDist = Math.max(3 * tol, medRange * 0.12);
    if (nearestDist === null || nearestDist > middleDist)
      return mk("MIDDLE", "MIDDLE",
        "Mid-range, nearest node " + (nearest
          ? fmtD(nearestDist) + " pts away" : "outside window") +
        " — no level to lean on", nearest, nearestDist);
    // Near a node but none of the above: lean on nearest-side wording.
    if (behind && behindDist <= middleDist && behindDist <= aheadDist)
      return mk("AT_NODE", "AT NODE",
      dirWord + " near " + sideWord + " node " + fmtP(behind.price) + " (" +
      fmtD(behindDist) + " pts) — planned level nearby", behind, behindDist);
    return mk("MIDDLE", "MIDDLE",
      "Mid-range, nearest node " + fmtD(nearestDist) +
      " pts away — no level to lean on", nearest, nearestDist);
  }

  /* Value-migration tag (Fresh Dec 30 2026, shadow): "don't count the
     touches" — where volume is building matters more than tap count.
     Rolling 45m POC vs prior-window POC (migration), price distance from
     rolling POC (alone), POC beyond node (acceptance), price back across
     POC (breakout off). Priors uncalibrated: migration ES 4 / NQ 15 pts
     per ~30m, alone ES 10 / NQ 40 pts beyond rolling POC, acceptance =
     rolling + last-10m POC both beyond node. Context only: no vote,
     grade, sizing, or confluence effect. Candles {t,o,h,l,c,v} or
     [t,o,h,l,c,v] arrays, volume-bearing. */
  function pocOfBars(bars, bucket) {
    var vols = {}, total = 0;
    bars.forEach(function (b) {
      var h = b.h, l = b.l, v = b.v || 0;
      if (!(v > 0) || !(h >= l)) return;
      var loI = Math.floor(l / bucket), hiI = Math.floor(h / bucket);
      var span = Math.max(h - l, 1e-9);
      for (var k = loI; k <= hiI; k++) {
        var ov = Math.min(h, (k + 1) * bucket) - Math.max(l, k * bucket);
        if (ov <= 0 && hiI > loI) continue;
        vols[k] = (vols[k] || 0) + (hiI === loI ? v : v * Math.max(ov, 0) / span);
      }
      total += v;
    });
    var idx = Object.keys(vols).map(Number);
    if (!idx.length || total <= 0) return null;
    var pocI = idx.reduce(function (a, k) { return vols[k] > vols[a] ? k : a; }, idx[0]);
    return (pocI + 0.5) * bucket;
  }
  function valueTagFor(o) {
    if (!o || o.price == null || !o.candles || !o.candles.length) return null;
    var sym = o.sym || "ES";
    var bucket = o.bucket || (sym === "NQ" ? 5 : sym === "BTC" ? 50 : 1);
    var migT = o.migPts || (sym === "NQ" ? 15 : sym === "BTC" ? 150 : 4);
    var aloneT = o.alonePts || (sym === "NQ" ? 40 : sym === "BTC" ? 400 : 10);
    var bars = o.candles.map(function (b) {
      return Array.isArray(b) ? { t: b[0], o: b[1], h: b[2], l: b[3], c: b[4], v: b[5] || 0 } : b;
    }).filter(function (b) { return b && b.t != null && (b.v || 0) > 0 && isFinite(b.c); })
      .sort(function (a, b) { return a.t - b.t; });
    if (!bars.length) return null;
    var now = o.now || bars[bars.length - 1].t + 60000;
    var spanMin = (bars[bars.length - 1].t - bars[0].t) / 60000;
    var win = function (fromMin, toMin) {
      return bars.filter(function (b) {
        return b.t >= now - fromMin * 60000 && b.t < now - toMin * 60000;
      });
    };
    var roll = pocOfBars(win(45, 0), bucket);
    var prior = pocOfBars(win(75, 30), bucket);
    var last10 = pocOfBars(win(10, 0), bucket);
    var session = pocOfBars(bars, bucket);
    var dir = o.dir || 0, price = o.price;
    var mig = (roll != null && prior != null) ? roll - prior : null;
    var base = { shadow: true, rollingPoc: roll, priorPoc: prior,
      sessionPoc: session, migrationPts: mig, spanMin: Math.round(spanMin),
      priceVsPocPts: roll != null ? price - roll : null };
    var fmtD = function (v) { return Math.round(Math.abs(v) * 10) / 10; };
    function mk(tag, label, text) {
      return Object.assign({}, base, { tag: tag, label: label, text: text });
    }
    if (spanMin < 45 || roll == null)
      return mk("BUILDING", "VALUE BUILDING",
        "value building — " + Math.round(spanMin) + " min of volume so far (needs 45)");
    // ACCEPTANCE: volume building beyond the node, held ~10m.
    if (dir && o.nodePrice != null && roll != null && last10 != null &&
        (roll - o.nodePrice) * dir > 0 && (last10 - o.nodePrice) * dir > 0)
      return mk("ACCEPTANCE", "ACCEPTANCE",
        "enough volume through the node — value accepted " + (dir > 0 ? "above" : "below") + ", POC " +
        fmtD(roll - o.nodePrice) + " pts beyond");
    // BREAKOUT OFF: value migrated with the move, price back across POC.
    if (dir && mig != null && mig * dir >= migT && (price - roll) * dir < 0)
      return mk("BREAKOUT_OFF", "BREAKOUT OFF",
        "price back " + (dir > 0 ? "below" : "above") + " the POC — breakout off, volume didn't hold, watch out");
    // PRICE ALONE: price far beyond rolling POC, value not following.
    if (roll != null && Math.abs(price - roll) >= aloneT &&
        (mig == null || mig * Math.sign(price - roll) < migT))
      return mk("PRICE_ALONE", "PRICE ALONE",
        "price " + fmtD(price - roll) + " pts " + (price > roll ? "above" : "below") +
        " rolling POC, value not following — need more volume to get through, watch out");
    if (mig != null && mig >= migT)
      return mk("VALUE_MOVING_UP", "VALUE MOVING UP",
        "value climbing — rolling POC up " + fmtD(mig) + " pts, enough volume building to get through");
    if (mig != null && mig <= -migT)
      return mk("VALUE_MOVING_DOWN", "VALUE MOVING DOWN",
        "value sliding — rolling POC down " + fmtD(mig) + " pts, enough volume building to get through");
    return mk("VALUE_STEADY", "VALUE STEADY",
      "value steady — rolling POC " + fmtD(price - roll) + " pts " +
      (price >= roll ? "below" : "above") + " price, no migration");
  }

  var api = {
    computePressure: computePressure,
    computeExactPressure: computeExactPressure,
    computeTags: computeTags,
    recomputeZones: recomputeZones,
    recomputeBounce: recomputeBounce,
    applyExactLevels: applyExactLevels,
    applyExactOrbEnv: applyExactOrbEnv,
    exactOrbScan: exactOrbScan,
    exactShadowRead: exactShadowRead,
    exactAreaWarnings: exactAreaWarnings,
    exactKeyLevels: exactKeyLevels,
    buildMag7: buildMag7,
    buildSessionClock: buildSessionClock,
    recomputeDerived: recomputeDerived,
    buildNodeZones: buildNodeZones,
    nodeTagFor: nodeTagFor,
    valueTagFor: valueTagFor,
    agg5: agg5,
    magOrb: magOrb
  };
  root.MVExtras = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
