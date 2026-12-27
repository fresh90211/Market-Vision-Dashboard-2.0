/* Railway relay live-tick client — inserted into site/index.html after
 * pollExact() by dashboard-relay.patch (prepared, NOT pushed).
 * Set MV_RELAY_URL to the Railway domain Fresh generates, e.g.
 * 'wss://market-vision-relay.up.railway.app/ws'. Empty = disabled.
 * Ticks merge into i.exactCme (seed tape/profile/shadow fields preserved);
 * headline/bid/ask/age update live, signal math stays on the 1m engine.
 * Relay down => pollExact() seed path continues untouched. */
const MV_RELAY_URL='';
let relayBackoff=1000,relayRenderTimer=null;
function relayApply(updates){
  if(!SEED||!updates)return;let changed=false;
  for(const i of SEED.payload.instruments){
    const u=updates[i.symbol];if(!u||u.receivedAtMs==null)continue;
    const cur=i.exactCme||{};
    if(cur.receivedAtMs&&u.receivedAtMs<cur.receivedAtMs)continue;
    i.exactCme=Object.assign({},cur,u,{relayFeed:true});changed=true;
  }
  if(changed&&!relayRenderTimer)
    relayRenderTimer=setTimeout(()=>{relayRenderTimer=null;applyLive();},250);
}
function connectRelay(){
  if(!MV_RELAY_URL)return;
  let ws;
  try{ws=new WebSocket(MV_RELAY_URL);}catch(e){return;}
  ws.onopen=()=>{relayBackoff=1000;};
  ws.onmessage=ev=>{
    let m;try{m=JSON.parse(ev.data);}catch(e){return;}
    if(m.type==='snapshot'&&m.instruments){
      const updates={};
      for(const s of['ES','NQ']){const x=m.instruments[s];
        if(x&&x.receivedAtMs)updates[s]=x;}
      relayApply(updates);
    }else if(m.type==='tick'){relayApply(m.updates);}
    else if(m.type==='candleClose'){liveTick();}
    /* status frames: feed down/stale needs no action — exact age label
       already ages honestly and pollExact() keeps the seed path live. */
  };
  ws.onclose=()=>{
    setTimeout(connectRelay,relayBackoff);
    relayBackoff=Math.min(60000,relayBackoff*2);
  };
  ws.onerror=()=>{try{ws.close();}catch(e){}};
}
connectRelay();
