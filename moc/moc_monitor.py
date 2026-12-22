#!/usr/bin/env python3
"""MOC imbalance monitor: poll FinancialJuice public posts ~3:50 PM ET,
parse SPX/NDX/Dow/Mag7, apply Fresh's gates, log session JSON.
Analysis only. Sources: Telegram public preview + beta headline search page.
"""
import re, json, time, html, urllib.request, datetime, os
from zoneinfo import ZoneInfo
ET=ZoneInfo('America/New_York')
_DIR=os.path.dirname(os.path.abspath(__file__))
LOG=os.path.join(_DIR,'moc_log.json')
STATE=os.path.join(_DIR,'moc_state.json')
HISTORY=os.path.join(_DIR,'moc_history.json')  # durable per-session archive for Report Card (Dec 22)

def fetch(url):
    req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'})
    return urllib.request.urlopen(req,timeout=15).read().decode('utf-8','ignore')

def parse(text):
    t=html.unescape(re.sub(r'\s+',' ',re.sub('<[^>]+>',' ',text)))
    # Format A: S&P 500: -880.2 MLN NASDAQ 100: -1404.2 MLN DOW 30: ... MAG 7: ...
    m=re.search(r'S&P 500:?\s*([+-]?[\d,]+\.?\d*)\s*(MLN|BLN|M|B).*?NASDAQ 100:?\s*([+-]?[\d,]+\.?\d*)\s*(MLN|BLN|M|B).*?DOW 30:?\s*([+-]?[\d,]+\.?\d*)\s*(MLN|BLN|M|B).*?MAG 7:?\s*([+-]?[\d,]+\.?\d*)\s*(MLN|BLN|M|B)',t,re.I)
    if not m: return None
    vals=[]
    for i in (1,3,5,7):
        v=float(m.group(i).replace(',','')); u=m.group(i+1).upper()
        if u in ('BLN','B'): v*=1000
        vals.append(v)  # $ millions
    return dict(spx=vals[0],ndx=vals[1],dow=vals[2],mag7=vals[3])

def verdict(d):
    spx,ndx=d['spx'],d['ndx']; comb=spx+ndx
    aligned=(spx>0)==(ndx>0) and spx!=0 and ndx!=0
    solo=abs(spx)>=1500; combined=abs(comb)>=2500
    if not aligned: v,why='SKIP','SPX/NDX divergence'
    elif solo or combined:
        v='EXECUTE CALL' if spx>0 else 'EXECUTE PUT'
        why=('both thresholds' if solo and combined else 'solo threshold' if solo else 'combined threshold')
    else: v,why='SKIP',f"sub-threshold (solo short ${1500-abs(spx):,.0f}M, combined short ${2500-abs(comb):,.0f}M)"
    return dict(combined=comb,aligned=aligned,solo=solo,combined_gate=combined,verdict=v,reason=why)

def poll_once():
    for name,url in [('telegram','https://t.me/s/financialjuice')]:
        try:
            d=parse(fetch(url))
            if d: return name,d
        except Exception as e:
            print(name,'err',e)
    return None,None

def record(source,d,when):
    rec=dict(date=when.date().isoformat(),captured_et=when.isoformat(),source=source,**d,**verdict(d))
    log=json.load(open(LOG)) if os.path.exists(LOG) else []
    log=[r for r in log if r['date']!=rec['date']]+[rec]
    json.dump(log,open(LOG,'w'),indent=1); json.dump(rec,open(STATE,'w'),indent=1)
    hist=json.load(open(HISTORY)) if os.path.exists(HISTORY) else []
    hist=sorted([r for r in hist if r['date']!=rec['date']]+[rec],key=lambda r:r['date'])
    json.dump(hist,open(HISTORY,'w'),indent=1)
    return rec

if __name__=='__main__':
    import sys
    if '--test' in sys.argv:
        samples=["MOC IMBALANCE S&P 500: -880.2 MLN NASDAQ 100: -1404.2 MLN DOW 30: -49.5 MLN MAG 7: -14.3 MLN",
                 "MOC Imbalance - S&P 500: +2.19 bln, Nasdaq 100: +820 mln, Dow 30: +439 mln, Mag 7: -19 mln"]
        for s in samples:
            d=parse(s); print(d,verdict(d))
    elif '--watch' in sys.argv:
        # Approval-free capture (GitHub Actions moc.yml): process starts
        # ~3:39-3:44 PM ET, waits, polls every 5s 3:49:30-3:56, first
        # print wins. Late Actions start still polls immediately.
        rec=watch(interval=5)
        print('MOC_WATCH',rec)
        if '--inject' in sys.argv and rec:
            path=sys.argv[sys.argv.index('--inject')+1]
            data=json.load(open(path)); p=data.setdefault('payload',{})
            p['moc']={'date':rec['date'],'capturedEt':rec['captured_et'],
                'source':rec['source'],'spx':rec['spx'],'ndx':rec['ndx'],
                'dow':rec['dow'],'mag7':rec['mag7'],'combined':rec['combined'],
                'aligned':rec['aligned'],'solo':rec['solo'],
                'combinedGate':rec['combined_gate'],'verdict':rec['verdict'],
                'reason':rec['reason'],
                'note':"Fresh MOC guide rules, uncalibrated. Print 3:50 PM ET; hard flat 3:55-3:56 PM ET. Analysis only."}
            data['build']=data.get('build',0)+1
            json.dump(data,open(path,'w')); print('injected moc into',path,'build',data['build'])
    else:
        src,d=poll_once(); print(src,d,verdict(d) if d else '')

def watch(interval=5, start='15:49:30', end='15:56:00'):
    """Poll every `interval`s in the ET window; first new print wins.
    Fresh set interval=5s Dec 21: print lands right after 3:50."""
    today=datetime.datetime.now(ET).date().isoformat()
    seen=set()
    if os.path.exists(LOG):
        seen={r['date'] for r in json.load(open(LOG))}
    while True:
        now=datetime.datetime.now(ET)
        t=now.strftime('%H:%M:%S')
        if t>end: print('window closed, no print'); return None
        if t>=start and today not in seen:
            src,d=poll_once()
            print(now.isoformat(),src,d)
            if d: return record(src,d,now)
        time.sleep(interval)
