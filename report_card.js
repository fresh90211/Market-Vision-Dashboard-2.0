#!/usr/bin/env node
/* Market Vision daily Report Card (Fresh commissioned Dec 14 2026).
 * Replay-at-close design: reconstructs 9:30-16:00 ET minute-by-minute by
 * running the SAME engine_core.js logic the live page uses over the day's
 * Hyperliquid xyz index-perp proxy 1m candles (xyz:SP500 / XYZ100).
 * ES/NQ are proxies, NOT CME prints. Analysis only, never trades.
 * Grades uncalibrated. No delayed data votes: historical Finnhub tape/
 * breadth are unavailable in replay, so those env votes drop neutral.
 */
"use strict";
const fs = require("fs"), path = require("path"), { execFileSync } = require("child_process");
const BASE = __dirname;
require(path.join(BASE, "engine_core.js")); // sets globalThis.MVEngine
const E = globalThis.MVEngine;
const X = require(path.join(BASE, "engine_extras.js")); // 2.0 computeTags
/* Daily archive (Fresh Dec 20 2026): Hyperliquid 1m retention is only
 * ~3.5 days, so each report-card run archives the day's ES/NQ + macro
 * proxy candles and per-minute env votes into the ES/NQ learning journal
 * dir before they erase. Also logs 2.0 tag firings per episode. */
const JOURNAL_DIR = "/home/hatch/workspace/goals/vision-trader-desk/hidden_files/es_nq_learning";
function archiveDay(dateStr, payload) {
  try {
    const dir = path.join(JOURNAL_DIR, "data");
    fs.mkdirSync(dir, { recursive: true });
    const f = path.join(dir, "archive_" + dateStr + ".json");
    fs.writeFileSync(f, JSON.stringify(payload));
    console.log("archived", f, "candles ES/NQ",
      payload.candles.ES.length, payload.candles.NQ.length,
      "minutes", payload.minutes.length, "tagged episodes",
      payload.episodes.filter(e => e.tags && (e.tags.sponsored || e.tags.pumpFake)).length);
  } catch (e) { console.log("archive FAILED (card still built):", e.message); }
}
const HL = "https://api.hyperliquid.xyz/info";
const argDate = (process.argv.find(a => a.startsWith("--date=")) || "").slice(7);
const doPush = process.argv.includes("--push");

function etDateStr(ms){ const p=E.etParts(ms); return `${p.y}-${String(p.m).padStart(2,"0")}-${String(p.d).padStart(2,"0")}`; }
const todayET = etDateStr(Date.now());
const dateStr = argDate || todayET;
const [Y,M,D] = dateStr.split("-").map(Number);
const orbOpen = E.etWallToMs(Y,M,D,9,30), closeMs = E.etWallToMs(Y,M,D,16,0);
const fmtT = ms => new Date(ms).toLocaleTimeString("en-US",{timeZone:"America/New_York",hour:"numeric",minute:"2-digit"});
const r2 = n => n==null||!isFinite(n)?null:Math.round(n*100)/100;
const esc = s => String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

async function hl(body){ const r=await fetch(HL,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  if(!r.ok) throw new Error("Hyperliquid HTTP "+r.status); return r.json(); }
async function candles(coin,start,end){ const raw=await hl({type:"candleSnapshot",req:{coin,interval:"1m",startTime:start,endTime:end}});
  return raw.map(c=>({t:c.t,o:+c.o,h:+c.h,l:+c.l,c:+c.c,v:+c.v||0})).filter(c=>isFinite(c.c)).sort((a,b)=>a.t-b.t); }
async function candles5m(coin,start,end){ const out=[];
  for(let s0=start;s0<end;s0+=3*86400000){
    const raw=await hl({type:"candleSnapshot",req:{coin,interval:"5m",startTime:s0,endTime:Math.min(end,s0+3*86400000)}}).catch(()=>[]);
    (raw||[]).forEach(c=>out.push({t:c.t,o:+c.o,h:+c.h,l:+c.l,c:+c.c,v:+c.v||0})); }
  return out.filter(c=>isFinite(c.c)).sort((a,b)=>a.t-b.t); }

function futFromSeed(i){ if(!i) return {price:null,changePct:null,at:null,prevClose:null,daily:[]};
  const lvl={}; (i.levels||[]).forEach(l=>lvl[l.name]=l.price);
  const daily = lvl["Prior day close"]!=null?[{t:(i.futuresAnchorAt||Date.now())-86400000,
    h:lvl["Prior day high"]??lvl["Prior day close"],l:lvl["Prior day low"]??lvl["Prior day close"],c:lvl["Prior day close"]}]:[];
  return {price:i.futuresAnchor??null,changePct:i.dayChangePct??null,at:i.futuresAnchorAt??null,
    prevClose:lvl["Prior day close"]??null,daily}; }


/* ---- MOC imbalance tracking (Fresh Dec 22 2026) ----
 * Every Report Card carries the session's MOC print: numbers, alignment,
 * thresholds, verdict, flat-by, and a proxy outcome grade. Sources, in
 * merge order: moc/moc_log.json + publish/moc/moc_log.json (durable log,
 * committed by the moc.yml Actions capture), moc_history.json copies,
 * moc_state.json copies, and the seed payload.moc. Missing print renders
 * "no capture" — never omitted, never invented. Values are $ millions. */
function readJsonSafe(f){ try{ return JSON.parse(fs.readFileSync(f,"utf8")); }catch(e){ return null; } }
function normMoc(r){
  if(!r||!r.date) return null;
  const num=v=>v==null||!isFinite(+v)?null:+v;
  const spx=num(r.spx), ndx=num(r.ndx);
  return {date:r.date, capturedEt:r.captured_et||r.capturedEt||null,
    source:r.source||"unknown", spx, ndx, dow:num(r.dow), mag7:num(r.mag7),
    combined:num(r.combined)??(spx!=null&&ndx!=null?r2(spx+ndx):null),
    aligned:r.aligned??(spx!=null&&ndx!=null&&(spx>0)===(ndx>0)&&spx!==0&&ndx!==0),
    solo:r.solo??(spx!=null&&Math.abs(spx)>=1500),
    combinedGate:r.combined_gate??r.combinedGate??(spx!=null&&ndx!=null&&Math.abs(spx+ndx)>=2500),
    verdict:r.verdict||"SKIP", reason:r.reason||""};
}
function loadMocHistory(seedPayload){
  const byDate={};
  const add=r=>{ const n=normMoc(r); if(n) byDate[n.date]=Object.assign({},byDate[n.date]||{},n); };
  for(const rel of ["moc/moc_history.json","publish/moc/moc_history.json",
                    "moc/moc_log.json","publish/moc/moc_log.json"]){
    const v=readJsonSafe(path.join(BASE,rel)); if(Array.isArray(v)) v.forEach(add);
  }
  for(const rel of ["moc/moc_state.json","publish/moc/moc_state.json"]) add(readJsonSafe(path.join(BASE,rel)));
  if(seedPayload&&seedPayload.moc) add(seedPayload.moc);
  return byDate;
}
function saveMocHistory(byDate){
  const rows=Object.values(byDate).sort((a,b)=>a.date<b.date?-1:1);
  for(const rel of ["moc/moc_history.json","publish/moc/moc_history.json"]){
    try{ const f=path.join(BASE,rel); fs.mkdirSync(path.dirname(f),{recursive:true});
      fs.writeFileSync(f,JSON.stringify(rows,null,1)); }
    catch(e){ console.log("moc history write failed",rel,e.message); }
  }
  return rows;
}
function mocOutcome(rec,sessCandles){
  // Proxy grading on the same HL xyz candles as the replay. Reference =
  // 3:50 PM candle open (print lands ~3:50); endpoints = 3:55 PM (close
  // of 3:54 candle), flat window end 3:56 PM (close of 3:55 candle),
  // 4:00 PM close (close of 3:59 candle). Direction hit/miss only for
  // EXECUTE verdicts; SKIP is a no-trade (move shown, not graded).
  if(!rec) return null;
  const dir=rec.verdict==="EXECUTE CALL"?1:rec.verdict==="EXECUTE PUT"?-1:0;
  const at=(cnd,hh,mm)=>cnd.find(c=>c.t===E.etWallToMs(Y,M,D,hh,mm))||null;
  const out={};
  for(const sym of ["ES","NQ"]){
    const cnd=sessCandles[sym]||[];
    const ref=at(cnd,15,50), e355=at(cnd,15,54), e356=at(cnd,15,55), e400=at(cnd,15,59);
    if(!ref||!e355||!e400){ out[sym]={graded:false,note:"proxy candles unavailable for 3:50–4:00 window — outcome not graded"}; continue; }
    const mv=end=>({pts:r2(end.c-ref.o),pct:r2((end.c-ref.o)/ref.o*100),
      result:dir===0?"no-trade (SKIP)":(end.c-ref.o)*dir>0?"hit":(end.c-ref.o)*dir<0?"miss":"flat"});
    out[sym]={graded:true,ref:r2(ref.o),to355:mv(e355),
      toFlat:e356?mv(e356):null,toClose:mv(e400)};
  }
  return out;
}
function buildMoc(dateStr,seedPayload,sessCandles){
  const hist=loadMocHistory(seedPayload); saveMocHistory(hist);
  const rec=hist[dateStr]||null;
  const printMs=E.etWallToMs(Y,M,D,15,50);
  let latencySec=null;
  if(rec&&rec.capturedEt){ const c=Date.parse(rec.capturedEt);
    if(isFinite(c)) latencySec=Math.round((c-printMs)/1000); }
  return {date:dateStr,captured:!!rec,record:rec,latencySec,
    printTimeET:"3:50 PM",flatByET:"3:55–3:56 PM",
    thresholds:{soloSpxM:1500,combinedM:2500,alignmentRequired:true},
    outcome:mocOutcome(rec,sessCandles),
    historyCount:Object.keys(hist).length,
    note:rec?"MOC print from "+rec.source+"; outcome graded on Hyperliquid xyz proxy candles (replay), not CME/SPY/QQQ prints. Thresholds uncalibrated (Fresh guide rules)."
            :"No MOC capture recorded for this session in moc_log/moc_state/seed — labeled no-capture, not omitted. Nothing invented."};
}

const DIR = s => /LONG/.test(s)?1:/SHORT/.test(s)?-1:0;

async function main(){
  const seed = JSON.parse(fs.readFileSync(path.join(BASE,"publish","data.json"),"utf8"));
  const p = seed.payload, cache = (p.environment&&p.environment.cache)||{};
  const seedInst={}; p.instruments.forEach(i=>seedInst[i.symbol]=i);
  const start = orbOpen - 42*3600000;
  const macroSyms=[...E.MACRO_SYMBOLS,...E.OVERNIGHT_SYMBOLS].map(s=>s.symbol);
  const [esC,nqC,...macroC] = await Promise.all([
    candles("xyz:SP500",start,closeMs), candles("xyz:XYZ100",start,closeMs),
    ...macroSyms.map(s=>candles("xyz:"+s,start,closeMs).catch(()=>[]))]);
  const sessES = esC.filter(c=>c.t>=orbOpen&&c.t<closeMs), sessNQ=nqC.filter(c=>c.t>=orbOpen&&c.t<closeMs);
  if(sessES.length<60||sessNQ.length<60){
    archiveDay(dateStr,{date:dateStr,archivedAt:Date.now(),noData:true,
      source:"report_card.js (insufficient candles — archived what exists)",
      candles:{ES:esC,NQ:nqC,macro:{}},minutes:[],episodes:[]});
    console.log(JSON.stringify({date:dateStr,noData:true,esCandles:sessES.length,nqCandles:sessNQ.length,
      note:"Insufficient proxy candles — market holiday or feed gap; no card fabricated."}));
    return;
  }
  const macroBySym={}; macroSyms.forEach((s,i)=>{ const m=new Map(); macroC[i].forEach(c=>m.set(c.t,c.c)); macroBySym[s]=m; });
  const risk = Object.assign({}, seed.pnl.risk||{}, {settings:seed.pnl.settings,realized:seed.pnl.realized,remaining:seed.pnl.remaining});

  // Node-warning tag zones (Fresh Dec 30 2026, shadow): Attack Map zones
  // built from 5m proxy candles up to the session open only (no lookahead
  // into the graded day); episodes tagged at entry, graded by tag below.
  const nodeZones={};
  try{
    const [es5,nq5]=await Promise.all([
      candles5m("xyz:SP500",orbOpen-11*86400000,orbOpen),
      candles5m("xyz:XYZ100",orbOpen-11*86400000,orbOpen)]);
    nodeZones.ES=X.buildNodeZones(es5,"ES",orbOpen);
    nodeZones.NQ=X.buildNodeZones(nq5,"NQ",orbOpen);
  }catch(e){ console.log("node zones unavailable (tag grading skipped):",e.message); }

  // ---- minute-by-minute replay ----
  const minutes=[]; let prevEnv=null; const prevInst={};
  for(let t=orbOpen;t<closeMs;t+=60000){
    const now=t+60000, sess=E.sessionInfo(now);
    const slice=c=>c.filter(x=>x.t>=now-42*3600000&&x.t<=t);
    const mk=(symbol,coin,cnd)=>E.computeInstrument({symbol,coin,candles:slice(cnd),
      fut:futFromSeed(seedInst[symbol]),sess,now,risk,trades:null,
      prevRegime:(prevInst[symbol]||{}).regime||null,
      prevRegimeChangedAt:(prevInst[symbol]||{}).regimeChangedAt||null});
    const instruments=[mk("ES","xyz:SP500",esC),mk("NQ","xyz:XYZ100",nqC)];
    const mids={}; macroSyms.forEach(s=>{ const v=macroBySym[s].get(t); if(v!=null)mids["xyz:"+s]=v; });
    const env=E.buildEnvironment({now,sess,mids,dailyPrevClose:cache.dailyPrevClose||{},
      prevEnv:prevEnv||p.environment,mag7:null,
      tape:{ok:false,fetchedAt:null,quotes:[],volume:null},
      instruments,calendarEvents:cache.calendarEvents||[],calendarOk:!!cache.calendarOk,
      headlines:cache.headlines||[],headlinesOk:!!cache.headlinesOk,cacheAt:cache.at||now});
    instruments.forEach(i=>E.applyEnvironment(i,env,sess.cmeOpen));
    const pressureBySym={
      ES:X.computePressure({symbol:"ES",candles1m:esC.filter(c=>c.t<=t).slice(-180)},now),
      NQ:X.computePressure({symbol:"NQ",candles1m:nqC.filter(c=>c.t<=t).slice(-180)},now)};
    minutes.push({t,now,envScore:env.score,envState:env.state,
      reads:(env.reads||[]).map(r=>({id:r.id,vote:r.vote,score:r.score,weight:r.weight})),
      inst:instruments.map(i=>({symbol:i.symbol,signal:i.signal,grade:i.grade,price:i.price,
        target:i.target,invalidation:i.invalidation,regime:i.regime,regimeScore:i.regimeScore,
        vwap:i.vwap,vwapZ:i.vwapBands?i.vwapBands.z:null,
        relVol:i.flow?i.flow.relVol:null,orb:i.orb,
        pressure:pressureBySym[i.symbol]}))});
    prevEnv=env; instruments.forEach(i=>prevInst[i.symbol]=i);
  }

  // ---- episodes + grading ----
  const sessCandles={ES:sessES,NQ:sessNQ};
  const episodes=[];
  // Episode rule: directional signal opens an episode; same-direction
  // re-fires merge into it until the signal has been clear (WAIT/NO TRADE)
  // for >=5 consecutive minutes or flips direction. Prevents 1-minute
  // flicker inflating the count.
  for(const sym of ["ES","NQ"]){
    let cur=null, clearStreak=0;
    minutes.forEach((m,idx)=>{
      const i=m.inst.find(x=>x.symbol===sym), dir=DIR(i.signal);
      if(dir!==0 && cur && cur.dir===dir){
        cur.mins++; cur.signalEnd=m.t; clearStreak=0;
        if(i.grade&&!cur.grades.includes(i.grade))cur.grades.push(i.grade);
      } else if(dir!==0){
        if(cur)episodes.push(cur);
        cur={symbol:sym,dir,signal:i.signal,grade:i.grade,grades:[i.grade],start:m.t,
          entry:i.price,target:i.target,invalidation:i.invalidation,regime:i.regime,
          regimeScore:i.regimeScore,envScore:m.envScore,signalEnd:m.t,mins:1,
          pressure:i.pressure||null,
          nodeTag:(()=>{const bz=nodeZones[sym];if(!bz)return null;
            const nt=X.nodeTagFor({sym,dir,price:i.price,target:i.target,
              invalidation:i.invalidation,zones:bz.zones,tol:bz.tol,medRange:bz.medRange});
            return nt?{tag:nt.tag,label:nt.label,nodePrice:r2(nt.nodePrice),
              distPts:r2(nt.distPts),shadow:true}:null;})(),
          valueTag:(()=>{try{const bz=nodeZones[sym];
            const nt=bz?X.nodeTagFor({sym,dir,price:i.price,target:i.target,
              invalidation:i.invalidation,zones:bz.zones,tol:bz.tol,medRange:bz.medRange}):null;
            const vt=X.valueTagFor({sym,dir,price:i.price,
              nodePrice:nt?nt.nodePrice:null,now:m.t+60000,
              candles:sessCandles[sym].filter(c=>c.t<=m.t)});
            return vt?{tag:vt.tag,label:vt.label,rollingPoc:r2(vt.rollingPoc),
              sessionPoc:r2(vt.sessionPoc),migrationPts:r2(vt.migrationPts),
              source:"proxy 1m replay",shadow:true}:null;}catch(e){return null;}})(),
          tags:X.computeTags({signal:i.signal,grade:i.grade,regime:i.regime,price:i.price,
            target:i.target,invalidation:i.invalidation,flow:{relVol:i.relVol},
            vwapBands:i.vwapZ==null?null:{z:i.vwapZ}},
            {score:m.envScore,reads:m.reads},m.t)};
        clearStreak=0;
      } else if(cur){
        clearStreak++;
        if(clearStreak>=5){episodes.push(cur);cur=null;clearStreak=0;}
      }
    });
    if(cur)episodes.push(cur);
  }
  for(const ep of episodes){
    /* A1 alignment at episode entry (Fresh Dec 30 2026, shadow): same
       five checks as the live card — directional signal; grade A with
       votes agreeing or strong B (agree-against>=2, pump-fake cap
       disqualifies); node AT_NODE/CLEAR_RUNWAY; value participation
       confirms (ACCEPTANCE or migration aligned); counter-trend risk
       mitigated (replay has no bounce state, so proxied by no
       pump-fake flag — labeled). Absorption SPRINGING is not replayed,
       so springing=null here; the A1+SPRINGING split grades from the
       live mv-a1-log as episodes accumulate. */
    const t=ep.tags||{}, grade=t.pumpFake?"C":ep.grade;
    const migAligned=ep.valueTag&&((ep.valueTag.tag==="VALUE_MOVING_UP"&&ep.dir>0)||(ep.valueTag.tag==="VALUE_MOVING_DOWN"&&ep.dir<0));
    ep.a1={a1:!!(((grade==="A"&&t.votesAgree>t.votesAgainst)||(grade==="B"&&(t.votesAgree-t.votesAgainst)>=2))
      &&ep.nodeTag&&(ep.nodeTag.tag==="AT_NODE"||ep.nodeTag.tag==="CLEAR_RUNWAY")
      &&ep.valueTag&&(ep.valueTag.tag==="ACCEPTANCE"||migAligned)
      &&!t.pumpFake),
      springing:null,counterProxy:"no pump-fake flag (bounce state not replayed)",
      source:"proxy replay",shadow:true};
    const cnd=sessCandles[ep.symbol].filter(c=>c.t>ep.start);
    let mfe=0,mae=0,outcome="expired at close",outcomeAt=closeMs,ambiguous=false;
    for(const c of cnd){
      const fav=ep.dir>0?c.h-ep.entry:ep.entry-c.l, adv=ep.dir>0?ep.entry-c.l:c.h-ep.entry;
      mfe=Math.max(mfe,fav); mae=Math.max(mae,adv);
      const hitT=ep.target!=null&&(ep.dir>0?c.h>=ep.target:c.l<=ep.target);
      const hitI=ep.invalidation!=null&&(ep.dir>0?c.l<=ep.invalidation:c.h>=ep.invalidation);
      if(hitT&&hitI){ambiguous=true;outcome="invalidated (same candle as target — counted conservative)";outcomeAt=c.t;break;}
      if(hitT){outcome="target hit";outcomeAt=c.t;break;}
      if(hitI){outcome="invalidated";outcomeAt=c.t;break;}
    }
    ep.mfe=r2(mfe); ep.mae=r2(mae); ep.outcome=outcome; ep.outcomeAt=outcomeAt; ep.ambiguous=ambiguous;
    ep.durationMin=Math.round((outcomeAt-ep.start)/60000);
    ep.bestGrade=["A","B","C"].find(g=>ep.grades.includes(g))||ep.grade;
  }
  episodes.sort((a,b)=>a.start-b.start);
  const hits=episodes.filter(e=>e.outcome==="target hit");
  const avg=a=>a.length?r2(a.reduce((s,x)=>s+x,0)/a.length):null;
  const summary={fired:episodes.length,hits:hits.length,
    hitRate:episodes.length?r2(hits.length/episodes.length*100):null,
    avgMFE:avg(episodes.map(e=>e.mfe)),avgMAE:avg(episodes.map(e=>e.mae)),
    byGrade:["A","B","C"].map(g=>{const es=episodes.filter(e=>e.bestGrade===g);
      return {grade:g,n:es.length,hits:es.filter(e=>e.outcome==="target hit").length};}).filter(x=>x.n),
    byNodeTag:["AT_NODE","INTO_WALL","MIDDLE","CLEAR_RUNWAY"].map(tag=>{
      const es=episodes.filter(e=>e.nodeTag&&e.nodeTag.tag===tag);
      return {tag,n:es.length,hits:es.filter(e=>e.outcome==="target hit").length,
        hitRate:es.length?r2(es.filter(e=>e.outcome==="target hit").length/es.length*100):null,
        avgMFE:avg(es.map(e=>e.mfe)),avgMAE:avg(es.map(e=>e.mae))};}).filter(x=>x.n),
    byValueTag:["VALUE_MOVING_UP","VALUE_MOVING_DOWN","PRICE_ALONE","ACCEPTANCE","BREAKOUT_OFF","VALUE_STEADY","BUILDING"].map(tag=>{
      const es=episodes.filter(e=>e.valueTag&&e.valueTag.tag===tag);
      return {tag,n:es.length,hits:es.filter(e=>e.outcome==="target hit").length,
        hitRate:es.length?r2(es.filter(e=>e.outcome==="target hit").length/es.length*100):null,
        avgMFE:avg(es.map(e=>e.mfe)),avgMAE:avg(es.map(e=>e.mae))};}).filter(x=>x.n),
    byA1:["A1","A1+SPRINGING","NON_A1"].map(tag=>{
      const es=episodes.filter(e=>tag==="A1"?(e.a1&&e.a1.a1&&e.a1.springing!==true)
        :tag==="A1+SPRINGING"?(e.a1&&e.a1.a1&&e.a1.springing===true)
        :!(e.a1&&e.a1.a1));
      return {tag,n:es.length,hits:es.filter(e=>e.outcome==="target hit").length,
        hitRate:es.length?r2(es.filter(e=>e.outcome==="target hit").length/es.length*100):null,
        avgMFE:avg(es.map(e=>e.mfe)),avgMAE:avg(es.map(e=>e.mae))};}).filter(x=>x.n)};

  // ---- market analytics ----
  function analytics(sym,cnd){
    const hi=cnd.reduce((a,c)=>c.h>a.h?c:a), lo=cnd.reduce((a,c)=>c.l<a.l?c:a);
    let pv=0,vv=0; cnd.forEach(c=>{const tp=(c.h+c.l+c.c)/3;pv+=tp*c.v;vv+=c.v;});
    const vwap=vv?pv/vv:null;
    const orbC=cnd.filter(c=>c.t<orbOpen+15*60000);
    const orbHi=Math.max(...orbC.map(c=>c.h)),orbLo=Math.min(...orbC.map(c=>c.l)),orbRange=orbHi-orbLo;
    // 30-min windows: efficiency = |net| / path
    const windows=[];
    for(let s=orbOpen;s<closeMs;s+=30*60000){
      const w=cnd.filter(c=>c.t>=s&&c.t<s+30*60000); if(w.length<10)continue;
      let path=0; for(let i=1;i<w.length;i++)path+=Math.abs(w[i].c-w[i-1].c);
      const net=w[w.length-1].c-w[0].o, range=Math.max(...w.map(c=>c.h))-Math.min(...w.map(c=>c.l));
      const eff=path?Math.abs(net)/path:0;
      const kind=(eff<0.18&&range<0.9*orbRange)?"chop":(eff>=0.35&&Math.abs(net)>=0.5*orbRange)?"solid move":"mixed";
      windows.push({start:s,end:s+30*60000,net:r2(net),range:r2(range),eff:r2(eff),kind});
    }
    // zigzag swings on 1m closes, reversal threshold documented
    const thresh=Math.max(sym==="ES"?10:30,0.25*orbRange);
    const swings=[];
    let dirS=0, hiT=cnd[0].t,hiP=cnd[0].c, loT=cnd[0].t,loP=cnd[0].c;
    let startT=cnd[0].t,startP=cnd[0].c,extT=cnd[0].t,extP=cnd[0].c;
    for(const c of cnd){
      if(dirS===0){
        if(c.c>hiP){hiP=c.c;hiT=c.t;} if(c.c<loP){loP=c.c;loT=c.t;}
        if(hiP-loP>=thresh){ // first swing direction = whichever extreme came first
          if(loT<hiT){dirS=1;startT=loT;startP=loP;extT=hiT;extP=hiP;}
          else{dirS=-1;startT=hiT;startP=hiP;extT=loT;extP=loP;}
        }
      } else if(dirS===1){
        if(c.c>extP){extP=c.c;extT=c.t;}
        else if(extP-c.c>=thresh){ swings.push({dir:1,start:startT,end:extT,from:r2(startP),to:r2(extP),pts:r2(extP-startP),mins:Math.round((extT-startT)/60000)});
          dirS=-1;startT=extT;startP=extP;extT=c.t;extP=c.c; }
      } else {
        if(c.c<extP){extP=c.c;extT=c.t;}
        else if(c.c-extP>=thresh){ swings.push({dir:-1,start:startT,end:extT,from:r2(startP),to:r2(extP),pts:r2(startP-extP),mins:Math.round((extT-startT)/60000)});
          dirS=1;startT=extT;startP=extP;extT=c.t;extP=c.c; }
      }
    }
    if(dirS!==0&&Math.abs(extP-startP)>=thresh)swings.push({dir:dirS,start:startT,end:extT,from:r2(startP),to:r2(extP),pts:r2(Math.abs(extP-startP)),mins:Math.round((extT-startT)/60000)});
    const topMoves=[...swings].sort((a,b)=>b.pts-a.pts).slice(0,3).sort((a,b)=>a.start-b.start);
    const phases=[["First hour 9:30–10:30",orbOpen,orbOpen+3600000],["Mid-morning 10:30–12:00",orbOpen+3600000,E.etWallToMs(Y,M,D,12,0)],
      ["Lunch 12:00–1:00",E.etWallToMs(Y,M,D,12,0),E.etWallToMs(Y,M,D,13,0)],["Afternoon 1:00–3:00",E.etWallToMs(Y,M,D,13,0),E.etWallToMs(Y,M,D,15,0)],
      ["Power hour 3:00–4:00",E.etWallToMs(Y,M,D,15,0),closeMs]].map(([name,s,e])=>{
      const w=cnd.filter(c=>c.t>=s&&c.t<e); if(!w.length)return{name,net:null,range:null};
      return{name,net:r2(w[w.length-1].c-w[0].o),range:r2(Math.max(...w.map(c=>c.h))-Math.min(...w.map(c=>c.l)))};});
    const lastMin=minutes[minutes.length-1].inst.find(i=>i.symbol===sym);
    return {symbol:sym,open:cnd[0].o,close:cnd[cnd.length-1].c,high:hi.h,highAt:hi.t,low:lo.l,lowAt:lo.t,
      range:r2(hi.h-lo.l),vwap:r2(vwap),closeVsVwap:vwap?r2(cnd[cnd.length-1].c-vwap):null,
      orb:{high:orbHi,low:orbLo,range:r2(orbRange),engine:lastMin.orb},
      windows,topMoves,swings:swings.length,phases,thresh:r2(thresh)};
  }
  const A={ES:analytics("ES",sessES),NQ:analytics("NQ",sessNQ)};

  // headlines timing check (correlation only)
  const headlines=(p.environment.headlines||[]).filter(h=>h.at>=orbOpen-3600000&&h.at<closeMs).map(h=>{
    const before=sessES.filter(c=>c.t<h.at).slice(-1)[0], after=sessES.filter(c=>c.t>=h.at+15*60000)[0];
    return {title:h.title,at:h.at,tag:h.tag,esMove15m:(before&&after)?r2(after.c-before.c):null};});
  const catalystsToday=(p.catalysts.todayEvents||[]);

  const envArc={open:minutes[0].envScore,close:minutes[minutes.length-1].envScore,
    min:Math.min(...minutes.map(m=>m.envScore)),max:Math.max(...minutes.map(m=>m.envScore))};
  const best=[...episodes].sort((a,b)=>b.mfe-a.mfe)[0]||null;
  const worst=[...episodes].sort((a,b)=>(b.mae-b.mfe)-(a.mae-a.mfe))[0]||null;
  const validation={
    at1605:(()=>{const m=minutes.find(x=>x.t===E.etWallToMs(Y,M,D,16,4))||minutes[minutes.length-1];
      return {env:m.envScore,inst:m.inst.map(i=>({symbol:i.symbol,signal:i.signal,grade:i.grade,regime:i.regime,score:i.regimeScore}))};})(),
    orbES:A.ES.orb.engine,orbNQ:A.NQ.orb.engine};

  const moc=buildMoc(dateStr,p,{ES:sessES,NQ:sessNQ});
  const footprint=loadFootprintGrades(dateStr);
  const data={date:dateStr,generatedAt:Date.now(),replay:true,summary,episodes,A,envArc,best,worst,moc,
    headlines,catalystsToday,validation,footprint,
    seedCrossCheck:{build:seed.build,engineAsOf:p.engineAsOf,
      instruments:p.instruments.map(i=>({symbol:i.symbol,signal:i.signal,grade:i.grade,regime:i.regime,score:i.regimeScore})),
      envScore:p.environment.score}};
  // daily archive into learning journal (candles + env votes + 2.0 tags)
  const macroCandles={}; macroSyms.forEach((s,idx)=>{macroCandles[s]=macroC[idx].filter(c=>c.t>=orbOpen-42*3600000&&c.t<closeMs);});
  archiveDay(dateStr,{date:dateStr,archivedAt:Date.now(),source:"report_card.js replay (HL xyz proxies, not CME)",
    candles:{ES:esC.filter(c=>c.t>=orbOpen-42*3600000&&c.t<closeMs),
             NQ:nqC.filter(c=>c.t>=orbOpen-42*3600000&&c.t<closeMs),macro:macroCandles},
    minutes,episodes});
  const outDir=path.join(BASE,"publish","report-cards"); fs.mkdirSync(outDir,{recursive:true});
  fs.writeFileSync(path.join(outDir,dateStr+".json"),JSON.stringify(data,null,1));
  fs.writeFileSync(path.join(outDir,dateStr+".html"),render(data));
  // archive index
  const cards=fs.readdirSync(outDir).filter(f=>/^\d{4}-\d{2}-\d{2}\.json$/.test(f)).sort().reverse()
    .map(f=>{const d=JSON.parse(fs.readFileSync(path.join(outDir,f),"utf8"));
      return {date:d.date,fired:d.summary.fired,hitRate:d.summary.hitRate,mocVerdict:d.moc&&d.moc.record?d.moc.record.verdict:(d.moc?"no capture":"—")};});
  fs.writeFileSync(path.join(outDir,"index.html"),renderIndex(cards));
  // mirror to site/
  const siteDir=path.join(BASE,"site","report-cards"); fs.mkdirSync(siteDir,{recursive:true});
  for(const f of fs.readdirSync(outDir)) fs.copyFileSync(path.join(outDir,f),path.join(siteDir,f));
  console.log(JSON.stringify({date:dateStr,summary,envArc,moc:{captured:moc.captured,verdict:moc.record?moc.record.verdict:null,latencySec:moc.latencySec,outcome:moc.outcome},
    es:{range:A.ES.range,close:A.ES.close,orb:A.ES.orb.engine.state,top:A.ES.topMoves},
    nq:{range:A.NQ.range,close:A.NQ.close,orb:A.NQ.orb.engine.state,top:A.NQ.topMoves},
    validation:validation.at1605,best,worst},null,1));
  if(doPush) push(dateStr);
}


async function mocBackfill(){
  const outDir=path.join(BASE,"publish","report-cards");
  const jf=path.join(outDir,dateStr+".json");
  const data=JSON.parse(fs.readFileSync(jf,"utf8"));
  const seed=readJsonSafe(path.join(BASE,"publish","data.json"))||{};
  // Prefer archived candles (exact replay source); fall back to HL fetch.
  let sess=null;
  const arch=readJsonSafe(path.join(JOURNAL_DIR,"data","archive_"+dateStr+".json"));
  if(arch&&arch.candles&&arch.candles.ES&&arch.candles.NQ)
    sess={ES:arch.candles.ES.filter(c=>c.t>=orbOpen&&c.t<closeMs),
          NQ:arch.candles.NQ.filter(c=>c.t>=orbOpen&&c.t<closeMs)};
  if(!sess||sess.ES.length<60){
    const [esC,nqC]=await Promise.all([candles("xyz:SP500",orbOpen,closeMs),candles("xyz:XYZ100",orbOpen,closeMs)]);
    sess={ES:esC,NQ:nqC};
  }
  data.moc=buildMoc(dateStr,seed.payload||{},sess);
  fs.writeFileSync(jf,JSON.stringify(data,null,1));
  fs.writeFileSync(path.join(outDir,dateStr+".html"),render(data));
  const cards=fs.readdirSync(outDir).filter(f=>/^\d{4}-\d{2}-\d{2}\.json$/.test(f)).sort().reverse()
    .map(f=>{const d=JSON.parse(fs.readFileSync(path.join(outDir,f),"utf8"));
      return {date:d.date,fired:d.summary.fired,hitRate:d.summary.hitRate,mocVerdict:d.moc&&d.moc.record?d.moc.record.verdict:(d.moc?"no capture":"—")};});
  fs.writeFileSync(path.join(outDir,"index.html"),renderIndex(cards));
  const siteDir=path.join(BASE,"site","report-cards"); fs.mkdirSync(siteDir,{recursive:true});
  for(const f of fs.readdirSync(outDir)) fs.copyFileSync(path.join(outDir,f),path.join(siteDir,f));
  console.log(JSON.stringify({date:dateStr,mocBackfill:true,moc:data.moc},null,1));
}


/* ---- Footprint evidence (Fresh Dec 27 2026, shadow/no vote) ----
 * Reads footprint_grade_log.json (footprint_grade_collector.py polls the
 * relay /footprint-grades every 5m). Every fired trapped flag graded:
 * did it go the other way, how many points. Small-n labeled, never padded. */
function loadFootprintGrades(dateStr){
  const store=readJsonSafe(path.join(BASE,"footprint_grade_log.json"));
  if(!store||!Array.isArray(store.grades)) return {captured:false,grades:[],suppressed:{}};
  const dayStart=E.etWallToMs(Y,M,D,0,0), dayEnd=dayStart+86400000;
  return {captured:true,lastCollectedAt:store.lastCollectedAt||null,
    suppressed:store.suppressed||{},
    grades:store.grades.filter(g=>g.firedAtMs>=dayStart&&g.firedAtMs<dayEnd)};
}
function footprintSec(fp){
  if(!fp||!fp.captured) return `<h2>Footprint evidence — trapped flags graded</h2><div class="card"><p><b>No grade log yet</b> — collector has not run or relay had no flags. Labeled, not omitted; nothing invented. Shadow, no vote.</p></div>`;
  const unit=g=>g.product==="BTC"?"$":" pts";
  const line=g=>{
    const who=g.trapped==="buyers"?"Buyers trapped":"Sellers trapped";
    const mv=g.moves&&g.moves.m30!=null?g.moves.m30:(g.moves&&g.moves.m15);
    const horizon=g.moves&&g.moves.m30!=null?"30m":"15m";
    const dirWord=mv==null?"still grading":(g.dir<0?(mv>=0?`-${mv}`:`+${-mv}`):(mv>=0?`+${mv}`:`-${-mv}`))+unit(g)+` in ${horizon}`;
    return `<tr><td>${who} ${g.product} ${g.level.toLocaleString()} ${fmtT(g.firedAtMs)}</td><td>${dirWord}</td><td class="dn">worst +${g.mae}${unit(g)} first</td><td class="up">best +${g.mfe}${unit(g)}</td><td>${esc(g.outcome)}</td></tr>`;
  };
  const stats=["ES","NQ","BTC"].map(p=>{
    const done=fp.grades.filter(g=>g.product===p&&g.outcome!=="pending");
    if(!done.length) return `${p}: 0 graded`;
    const worked=done.filter(g=>g.outcome==="worked").length;
    const avg=a=>r2(a.reduce((x,y)=>x+y,0)/a.length);
    return `${p}: ${worked}/${done.length} worked (${r2(100*worked/done.length)}%) · avg best +${avg(done.map(g=>g.mfe))} · avg worst +${avg(done.map(g=>g.mae))}`;
  }).join(" · ");
  const sup=Object.entries(fp.suppressed).map(([k,v])=>`${k} ${v}`).join(" · ")||"—";
  return `<h2>Footprint evidence — trapped flags graded</h2><div class="card">
  <p class="mut">Every fired trapped flag, graded off relay prints: entry at flag, best/worst excursion, +15/+30/+60m move, acceptance through the level = failed. Cooldown/flicker re-fires counted, not graded (suppressed: ${sup}). <b>Shadow — no vote</b> until this evidence earns one. Small sample: read hit rates as anecdotes, not proof.</p>
  <p><b>${stats}</b></p>
  <div class="scroll"><table><tr><th>Flag</th><th>Move</th><th>Adverse</th><th>Favorable</th><th>Outcome</th></tr>${fp.grades.map(line).join("")||'<tr><td colspan="5">No trapped flags fired today.</td></tr>'}</table></div></div>`;
}
function render(d){
  const s=d.summary, A=d.A;
  const sigRows=d.episodes.map(e=>`<tr><td>${fmtT(e.start)}</td><td>${e.symbol}</td>
    <td class="${e.dir>0?"up":"dn"}">${esc(e.signal)}</td><td>${esc(e.bestGrade||"—")}</td>
    <td>${e.entry}</td><td>${e.target??"—"}</td><td>${e.invalidation??"—"}</td>
    <td class="up">+${e.mfe}</td><td class="dn">-${e.mae}</td><td>${e.durationMin}m</td>
    <td>${esc(e.outcome)} ${fmtT(e.outcomeAt)}</td><td>${e.nodeTag?esc(e.nodeTag.label):"—"}</td><td>${e.valueTag?esc(e.valueTag.label):"—"}</td><td>${e.a1&&e.a1.a1?(e.a1.springing===true?"★ A1+SPRINGING":"★ A1"):"—"}</td></tr>`).join("");
  const moveRows=sym=>A[sym].topMoves.map((m,i)=>`<tr><td>#${i+1}</td>
    <td class="${m.dir>0?"up":"dn"}">${m.dir>0?"▲ Up":"▼ Down"}</td><td>${fmtT(m.start)} → ${fmtT(m.end)}</td>
    <td>${m.pts} pts</td><td>${m.mins} min</td><td>${m.from} → ${m.to}</td></tr>`).join("");
  const winRows=sym=>A[sym].windows.map(w=>`<tr><td>${fmtT(w.start)}–${fmtT(w.end)}</td>
    <td class="${w.net>=0?"up":"dn"}">${w.net>=0?"+":""}${w.net}</td><td>${w.range}</td><td>${w.eff}</td>
    <td><span class="tag ${w.kind==="chop"?"chop":w.kind==="solid move"?"solid":""}">${w.kind}</span></td></tr>`).join("");
  const orbSec=sym=>{const o=A[sym].orb,e=o.engine;return `<div class="card"><h3>${sym} ORB 9:30–9:45 ET</h3>
    <p>High <b>${o.high}</b> · Low <b>${o.low}</b> · Range <b>${o.range} pts</b></p>
    <p>${esc(e.detail||e.state)}</p><p class="mut">State: ${esc(e.state)} · max extension ${e.extensionMultiple??"—"}× · retest: ${esc(e.retest||"—")}</p></div>`;};
  const dayStats=sym=>{const a=A[sym];return `<div class="card"><h3>${sym} day (proxy)</h3>
    <p>Open ${a.open} → Close ${a.close} · Range <b>${a.range} pts</b></p>
    <p>High ${a.high} (${fmtT(a.highAt)}) · Low ${a.low} (${fmtT(a.lowAt)})</p>
    <p>VWAP ${a.vwap} · close ${a.closeVsVwap>=0?"+":""}${a.closeVsVwap} vs VWAP</p>
    <table>${a.phases.map(ph=>`<tr><td>${ph.name}</td><td class="${ph.net>=0?"up":"dn"}">${ph.net>=0?"+":""}${ph.net}</td><td>range ${ph.range}</td></tr>`).join("")}</table></div>`;};

  const mocSec=(()=>{ const m=d.moc;
    if(!m) return `<h2>MOC imbalance</h2><div class="card"><p><b>No capture recorded</b> — this card predates MOC tracking or no print was captured. Labeled, not omitted; nothing invented.</p></div>`;
    if(!m.captured||!m.record) return `<h2>MOC imbalance — ${m.date}</h2><div class="card"><p><b>No capture</b> for this session (checked moc_log / moc_state / seed payload). Print window ${m.printTimeET} ET · flat-by ${m.flatByET} ET. ${esc(m.note)}</p></div>`;
    const r=m.record, money=v=>v==null?"—":(v<0?"−$":"+$")+(Math.abs(v)>=1000?(Math.abs(v)/1000).toFixed(2)+"B":Math.abs(v).toLocaleString()+"M");
    const lat=m.latencySec==null?"unknown":m.latencySec<=0?`≤0s as recorded (capture stamped at/before 3:50:00)`:`${m.latencySec}s after 3:50:00`;
    const oc=m.outcome||{};
    const ocRow=sym=>{ const o=oc[sym]; if(!o) return "";
      if(!o.graded) return `<tr><td>${sym} (proxy)</td><td colspan="4" class="mut">${esc(o.note)}</td></tr>`;
      const cell=x=>x?`<span class="${x.pts>0?"up":x.pts<0?"dn":""}">${x.pts>=0?"+":""}${x.pts} pts (${x.pct>=0?"+":""}${x.pct}%)</span> · <b>${esc(x.result)}</b>`:"—";
      return `<tr><td>${sym} (proxy, ref ${o.ref})</td><td>${cell(o.to355)}</td><td>${cell(o.toFlat)}</td><td>${cell(o.toClose)}</td></tr>`; };
    const vCls=r.verdict==="EXECUTE CALL"?"up":r.verdict==="EXECUTE PUT"?"dn":"";
    return `<h2>MOC imbalance — ${m.date}</h2><div class="card">
    <p><span class="big ${vCls}" style="font-size:24px">${esc(r.verdict)}</span> <span class="mut">${esc(r.reason)} · source ${esc(r.source)}</span></p>
    <table><tr><th>SPX</th><th>NDX</th><th>Combined</th><th>Dow 30</th><th>Mag 7</th><th>Aligned</th></tr>
    <tr><td>${money(r.spx)}</td><td>${money(r.ndx)}</td><td><b>${money(r.combined)}</b></td><td>${money(r.dow)}</td><td>${money(r.mag7)}</td><td>${r.aligned?"✓ yes":"✗ no"}</td></tr></table>
    <p class="mut">Print ${m.printTimeET} ET · captured ${esc(r.capturedEt||"—")} · latency ${lat} · flat-by ${m.flatByET} ET · thresholds: solo |SPX| ≥ $1.50B ${r.solo?"✓ triggered":"— not triggered"} · combined |SPX+NDX| ≥ $2.50B ${r.combinedGate?"✓ triggered":"— not triggered"} · alignment mandatory ${r.aligned?"✓":"✗"} · history: ${m.historyCount} session(s) tracked</p>
    <table><tr><th>Outcome (proxy replay)</th><th>3:50 → 3:55 PM</th><th>3:50 → 3:56 PM (flat)</th><th>3:50 → 4:00 PM close</th></tr>${ocRow("ES")}${ocRow("NQ")}</table>
    <p class="mut">${esc(m.note)} SKIP = no-trade, move shown ungraded. Direction grade only — no options P&L claimed.</p></div>`; })();
  const blurb=`Environment (replayed, tape/breadth votes neutral — no historical Finnhub tape) ran ${d.envArc.open} at the open to ${d.envArc.close} at the close (range ${d.envArc.min} to ${d.envArc.max}). `+
    `ES ranged ${A.ES.range} pts and closed ${A.ES.closeVsVwap>=0?"above":"below"} VWAP; NQ ranged ${A.NQ.range} pts. `+
    `${s.fired} directional signal episode${s.fired===1?"":"s"} fired; ${s.hits} hit target (${s.hitRate??"—"}%), average max favorable excursion ${s.avgMFE??"—"} pts vs average adverse ${s.avgMAE??"—"} pts. `+
    (d.best?`Best: ${d.best.symbol} ${d.best.signal} ${fmtT(d.best.start)} ran +${d.best.mfe} pts (${d.best.outcome}). `:"")+
    (d.worst&&d.worst!==d.best?`Weakest: ${d.worst.symbol} ${d.worst.signal} ${fmtT(d.worst.start)} went -${d.worst.mae} adverse vs +${d.worst.mfe} favorable (${d.worst.outcome}) — graded honestly, not hidden.`:"");
  return `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Market Vision Report Card — ${d.date}</title><style>
:root{--bg:#0b0f14;--surface:#131a22;--mut:#8a97a5;--txt:#e8eef4;--acc:#2dd4bf;--up:#34d399;--dn:#f87171;--warn:#fbbf24}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.55 -apple-system,"Segoe UI",Roboto,sans-serif;padding:16px;max-width:980px;margin:auto}
h1{font-size:26px;margin:4px 0}h2{font-size:19px;margin:26px 0 8px;color:var(--acc)}h3{margin:0 0 8px}
.card{background:var(--surface);border:1px solid #22303d;border-radius:12px;padding:14px;margin:10px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:10px}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:5px 6px;border-bottom:1px solid #22303d;text-align:left}
.up{color:var(--up)}.dn{color:var(--dn)}.mut{color:var(--mut);font-size:13px}
.big{font-size:34px;font-weight:700}.tag{padding:1px 8px;border-radius:99px;background:#22303d;font-size:12px}
.tag.chop{background:#3a2f12;color:var(--warn)}.tag.solid{background:#0f2f28;color:var(--acc)}
a{color:var(--acc)}.scroll{overflow-x:auto}</style></head><body>
<p class="mut"><a href="../">← Market Vision Dashboard</a> · <a href="./">Report Card archive</a></p>
<h1>Market Vision Report Card — ${d.date}</h1>
<p class="mut">Replay reconstruction: the same engine logic as the live page, re-run minute-by-minute over the day's Hyperliquid xyz index-perp proxy candles (ES = xyz:SP500, NQ = XYZ100 — <b>proxies, not CME prints</b>). Replay-at-close is the design: immune to push stalls. Analysis only — nothing places trades. Grades uncalibrated.</p>
<div class="grid">
<div class="card"><div class="mut">Signals fired (episodes)</div><div class="big">${s.fired}</div>
<p>${s.hits} target hits · hit rate <b>${s.hitRate??"—"}%</b></p>
<p class="mut">Avg MFE +${s.avgMFE??"—"} pts · avg adverse -${s.avgMAE??"—"} pts · by grade: ${s.byGrade.map(g=>`${g.grade}: ${g.hits}/${g.n}`).join(" · ")||"—"}</p></div>
<div class="card"><div class="mut">Environment arc (replayed)</div><div class="big">${d.envArc.open} → ${d.envArc.close}</div>
<p class="mut">Range ${d.envArc.min} to ${d.envArc.max}. Tape/breadth votes neutral in replay (no historical Finnhub tape) — arc is macro/overnight/structure only.</p></div>
</div>
<h2>Sentiment recap</h2><div class="card"><p>${esc(blurb)}</p></div>
<h2>Signal episodes</h2><p class="mut">Episode rule: a directional signal (LONG/SHORT SCALP OK or TREND LONG/SHORT) opens an episode; same-direction re-fires merge into it until the signal has been clear (WAIT/NO TRADE) for at least 5 consecutive minutes or flips direction — 1-minute flicker does not inflate the count. Entry/target/invalidation are from the first minute. MFE/MAE tracked on 1m candles until target, invalidation, or 4:00 PM close; both touched in one candle counts as invalidated (conservative).</p>
<div class="card scroll"><table><tr><th>Time ET</th><th>Sym</th><th>Signal</th><th>Grade</th><th>Entry</th><th>Target</th><th>Invalid.</th><th>MFE</th><th>MAE</th><th>Dur.</th><th>Outcome</th><th>Node tag (shadow)</th><th>Value tag (shadow)</th><th>A1 (shadow)</th></tr>${sigRows||'<tr><td colspan="14">No directional episodes fired.</td></tr>'}</table></div>
<h2>Three longest moves</h2><p class="mut">Zigzag swings on 1m closes; a swing ends when price reverses by the threshold (ES ${A.ES.thresh} pts, NQ ${A.NQ.thresh} pts = max(10/30, 0.25× ORB range)). Mechanical, no lookahead dressing — the final swing is only confirmed at the close.</p>
<div class="grid"><div class="card"><h3>ES</h3><table>${moveRows("ES")}</table></div>
<div class="card"><h3>NQ</h3><table>${moveRows("NQ")}</table></div></div>
<h2>ORB — and the rest of the day</h2><div class="grid">${orbSec("ES")}${orbSec("NQ")}</div>
<h2>Day stats & session phases</h2><div class="grid">${dayStats("ES")}${dayStats("NQ")}</div>
<h2>Chop vs solid-move windows</h2><p class="mut">30-min windows. Efficiency = |net move| ÷ path travelled. Chop = efficiency &lt; 0.18 and range &lt; 0.9× ORB range. Solid = efficiency ≥ 0.35 and |net| ≥ 0.5× ORB range.</p>
<div class="grid"><div class="card scroll"><h3>ES</h3><table><tr><th>Window ET</th><th>Net</th><th>Range</th><th>Eff.</th><th>Kind</th></tr>${winRows("ES")}</table></div>
<div class="card scroll"><h3>NQ</h3><table><tr><th>Window ET</th><th>Net</th><th>Range</th><th>Eff.</th><th>Kind</th></tr>${winRows("NQ")}</table></div></div>
${mocSec}
<h2>Node-warning tag evidence — graded by tag (shadow)</h2><div class="card">
<p class="mut">Attack Map node tag at episode entry (zones from 5m proxy candles up to the session open, no lookahead): AT NODE / INTO WALL / MIDDLE / CLEAR RUNWAY. Warning context only — no vote/grade/size effect until this evidence earns one. Small sample: read hit rates as anecdotes, not proof.</p>
${(s.byNodeTag&&s.byNodeTag.length)?`<table><tr><th>Tag</th><th>Episodes</th><th>Hits</th><th>Hit rate</th><th>Avg MFE</th><th>Avg MAE</th></tr>${s.byNodeTag.map(x=>`<tr><td>${esc(x.tag)}</td><td>${x.n}</td><td>${x.hits}</td><td>${x.hitRate??"—"}%</td><td class="up">+${x.avgMFE??"—"}</td><td class="dn">-${x.avgMAE??"—"}</td></tr>`).join("")}</table>`:'<p><b>No tagged episodes today</b> — labeled, not omitted.</p>'}
</div>
<h2>Value-migration tag evidence — graded by tag (shadow)</h2><div class="card">
<p class="mut">Value tag at episode entry from proxy 1m replay candles (rolling 45m POC vs prior window; exact CME history is not archived server-side, so replay is proxy-labeled): VALUE MOVING UP/DOWN / PRICE ALONE / ACCEPTANCE / BREAKOUT OFF / VALUE STEADY / BUILDING. "Don't count the touches" — context only, no vote/grade/size effect until evidence earns one. Cross-tab with node tag comes after enough episodes. Small sample: anecdotes, not proof.</p>
${(s.byValueTag&&s.byValueTag.length)?`<table><tr><th>Tag</th><th>Episodes</th><th>Hits</th><th>Hit rate</th><th>Avg MFE</th><th>Avg MAE</th></tr>${s.byValueTag.map(x=>`<tr><td>${esc(x.tag)}</td><td>${x.n}</td><td>${x.hits}</td><td>${x.hitRate??"—"}%</td><td class="up">+${x.avgMFE??"—"}</td><td class="dn">-${x.avgMAE??"—"}</td></tr>`).join("")}</table>`:'<p><b>No value-tagged episodes today</b> — labeled, not omitted.</p>'}
</div>
<h2>A1 alignment evidence — graded by tier (shadow)</h2><div class="card">
<p class="mut">A1 at episode entry: directional signal + grade A (votes agreeing) or strong B (agree−against ≥ 2) + node AT NODE/CLEAR RUNWAY + value participation confirms + counter-trend risk mitigated (replay proxy: no pump-fake flag; bounce state is not replayed). Absorption SPRINGING is not replayed, so A1+SPRINGING grades from the live mv-a1-log as episodes accumulate — replay rows count under A1. Alignment display only: node/POC/value share location evidence, not independent proofs. No vote/grade/size effect until this evidence earns one. Small sample: anecdotes, not proof.</p>
${(s.byA1&&s.byA1.length)?`<table><tr><th>Tier</th><th>Episodes</th><th>Hits</th><th>Hit rate</th><th>Avg MFE</th><th>Avg MAE</th></tr>${s.byA1.map(x=>`<tr><td>${esc(x.tag)}</td><td>${x.n}</td><td>${x.hits}</td><td>${x.hitRate??"—"}%</td><td class="up">+${x.avgMFE??"—"}</td><td class="dn">-${x.avgMAE??"—"}</td></tr>`).join("")}</table>`:'<p><b>No episodes today</b> — labeled, not omitted.</p>'}
</div>
${footprintSec(d.footprint)}
<h2>Headlines & catalysts</h2><div class="card">
${d.catalystsToday.length?`<p>Scheduled today: ${d.catalystsToday.map(c=>esc(c.title)+" "+esc(c.timeET||"")).join(" · ")}</p>`:`<p>No scheduled high/medium-impact catalysts on today's calendar feed.</p>`}
${d.headlines.length?`<table><tr><th>Time ET</th><th>Headline</th><th>ES move next 15m</th></tr>${d.headlines.map(h=>`<tr><td>${fmtT(h.at)}</td><td>${esc(h.title)}</td><td>${h.esMove15m==null?"—":(h.esMove15m>=0?"+":"")+h.esMove15m+" pts"}</td></tr>`).join("")}</table>
<p class="mut">Timing correlation only — a move after a headline is not proof the headline caused it.</p>`:`<p class="mut">No stored headlines inside the session window.</p>`}
</div>
<h2>Methodology & honesty</h2><div class="card mut">
<p>Proxy candles, not CME prints; basis vs futures varies. Replay uses closed 1m candles only, same engine_core.js as the live page, no threshold changes. Environment replay lacks historical Finnhub tape/breadth (neutral votes) and live aggressor trades, so env/signal timing can differ slightly from what the live page showed. Seed cross-check at generation: build ${d.seedCrossCheck.build}, env ${d.seedCrossCheck.envScore}, ${d.seedCrossCheck.instruments.map(i=>`${i.symbol} ${i.signal} ${i.regime} ${i.score}`).join(" · ")}.</p>
<p>Generated ${new Date(d.generatedAt).toLocaleString("en-US",{timeZone:"America/New_York"})} ET. Analysis only.</p></div>
</body></html>`;
}
function renderIndex(cards){
  return `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Market Vision Report Cards</title><style>body{background:#0b0f14;color:#e8eef4;font:15px/1.6 -apple-system,sans-serif;padding:16px;max-width:760px;margin:auto}a{color:#2dd4bf}td,th{padding:6px;border-bottom:1px solid #22303d;text-align:left}table{width:100%;border-collapse:collapse}</style></head><body>
<p><a href="../">← Market Vision Dashboard</a></p><h1>Market Vision Report Cards</h1>
<p>Daily ~4:30 PM ET replay grading of the day's signals. Proxy data, analysis only.</p>
<table><tr><th>Date</th><th>Signals</th><th>Hit rate</th><th>MOC verdict</th></tr>
${cards.map(c=>`<tr><td><a href="${c.date}.html">${c.date}</a></td><td>${c.fired}</td><td>${c.hitRate??"—"}%</td><td>${esc(c.mocVerdict||"—")}</td></tr>`).join("")}
</table></body></html>`;
}
function push(dateStr){
  // Push ALL locally built cards, not just today's: if a prior day's push
  // stalled on approval, the archive index would link to a 404. Including
  // every card makes the next successful push self-healing.
  const cardFiles=fs.readdirSync(path.join(BASE,"publish","report-cards"))
    .filter(f=>/^\d{4}-\d{2}-\d{2}\.(html|json)$/.test(f)).sort()
    .map(f=>"report-cards/"+f);
  const paths=[...cardFiles,"report-cards/index.html","index.html","moc/moc_history.json","moc/moc_log.json"];
  // secret scan
  for(const rel of paths){ const txt=fs.readFileSync(path.join(BASE,"publish",rel),"utf8");
    if(/(api[_-]?key|secret|token|password)\s*[:=]\s*["'][A-Za-z0-9_\-]{16,}/i.test(txt))
      throw new Error("secret-scan abort: "+rel); }
  const manifest="/tmp/mv_report_card_paths.txt";
  fs.writeFileSync(manifest,paths.join("\0")+"\0");
  const out=execFileSync("/opt/hatch/bin/github",["push-files","--owner","fresh90211",
    "--repo","Market-Vision-Dashboard-2.0","--branch","main",
    "--message",`Market Vision report card ${dateStr}`,
    "--source-dir",path.join(BASE,"publish"),"--paths-file",manifest],
    {encoding:"utf8",timeout:300000});
  const sha=(out.match(/\b[0-9a-f]{40}\b/)||[])[0];
  console.log("pushed",sha,paths);
  if(sha){ const syncPath=path.join(BASE,"publish.muse-github-snapshot-sync.json");
    const rec=fs.existsSync(syncPath)?JSON.parse(fs.readFileSync(syncPath,"utf8")):[];
    rec.push({owner:"fresh90211",repo:"Market-Vision-Dashboard-2.0",branch:"main",
      source_dir:path.join(BASE,"publish"),commit_sha:sha,paths});
    fs.writeFileSync(syncPath,JSON.stringify(rec,null,1)); }
}
(process.argv.includes("--moc-backfill")?mocBackfill():main()).catch(e=>{console.error(e);process.exit(1);});
