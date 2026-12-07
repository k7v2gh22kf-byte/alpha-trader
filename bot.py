"""Alpha Trader V1+ : comparaison en simulation uniquement, sans API privée."""
import os, json, time, math, threading, copy, tempfile, sys, base64, hmac
from pathlib import Path
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAIRS='XBTEUR ETHEUR SOLEUR XRPEUR ADAEUR DOTEUR LINKEUR AVAXEUR LTCEUR XDGEUR ATOMEUR UNIEUR AAVEEUR BCHEUR XLMEUR TRXEUR NEAREUR SUIEUR APTEUR ARBEUR OPEUR INJEUR FILEUR ALGOEUR'.split()
FEE=.008; SLIP=.001; INITIAL=100.; MAX_SPREAD=.005; MIN_VOLUME=100000.
ROOT=Path(os.getenv('RAILWAY_VOLUME_MOUNT_PATH','/data'))
FILE=ROOT/'alpha_v1_plus.json'; LOCK=threading.RLock()
PASSWORD=os.getenv('DASHBOARD_PASSWORD','')
LAST_REQUEST=0.

def utc(t=None):
    return datetime.fromtimestamp(time.time() if t is None else t,timezone.utc).isoformat()

def api(endpoint, **params):
    global LAST_REQUEST
    time.sleep(max(0,1.1-(time.monotonic()-LAST_REQUEST)))
    LAST_REQUEST=time.monotonic()
    req=Request('https://api.kraken.com/0/public/'+endpoint+'?'+urlencode(params),headers={'User-Agent':'AlphaPaper-V1Plus'})
    with urlopen(req,timeout=8) as r: d=json.load(r)
    if d['error']: raise ValueError(str(d['error']))
    return d['result']

def ema(values,n):
    v=sum(values[:n])/n; k=2/(n+1)
    for x in values[n:]: v=x*k+v*(1-k)
    return v

def signal(closes):
    if len(closes)<60 or any(not math.isfinite(x) or x<=0 for x in closes): raise ValueError('Cours invalides')
    fast,slow=ema(closes,12),ema(closes,48)
    return {'buy':fast>slow and closes[-1]>fast and closes[-1]>closes[-5], 'exit':fast<slow, 'score':fast/slow-1+closes[-1]/closes[-5]-1}

def candle(pair):
    d=api('OHLC',pair=pair,interval=15)
    key=next(k for k in d if k!='last'); rows=d[key][:-1]
    if len(rows)<60 or any(int(b[0])-int(a[0])!=900 for a,b in zip(rows[-60:],rows[-59:])): raise ValueError('Bougies insuffisantes ou manquantes')
    t=int(rows[-1][0]); f=signal([float(r[4]) for r in rows])
    return dict(f,key=key,t=t)

def quote(q):
    b,a=float(q['b'][0]),float(q['a'][0]); v=float(q['v'][1])*float(q['p'][1]); last=float(q['c'][0])
    if not all(math.isfinite(x) for x in (b,a,v,last)) or not 0<b<=a or v<0 or last<=0 or abs((b+a)/2/last-1)>.03: raise ValueError('Cotation incohérente')
    return dict(bid=b,ask=a,volume=v,spread=(a-b)/((a+b)/2))

def wallet():
    return dict(cash=100.,positions={},prices={},trades=[],realized=0.,fees=0.,closed=0,wins=0,peak=100.,dd=0.,cooldown={},entered={},paused=False,curve=[],reason='En attente')

def fresh():
    return dict(version='v1plus',started=utc(),updated=None,errors={},signals=0,feeds=0,original=wallet(),plus=wallet())

def liquidation(p,bid): return p['qty']*bid*(1-SLIP)*(1-FEE)
def equity(w): return w['cash']+sum(liquidation(p,w['prices'][k]) for k,p in w['positions'].items())

def buy(w,k,q,amount,t):
    if k in w['positions'] or amount<10 or amount>w['cash']: return False
    entry=q['ask']*(1+SLIP); fee=amount*FEE
    w['cash']-=amount; w['fees']+=fee; w['prices'][k]=q['bid']
    w['positions'][k]=dict(qty=(amount-fee)/entry,entry=entry,cost=amount,peak=q['bid'])
    w['entered'][k]=q['t']; w['trades'].append(dict(date=utc(t),actif=k,action='ACHAT',montant=round(amount,4),prix=entry))
    return True

def sell(w,k,bid,t,reason,plus):
    p=w['positions'].pop(k); gross=p['qty']*bid*(1-SLIP); fee=gross*FEE; proceeds=gross-fee; pnl=proceeds-p['cost']
    w['cash']+=proceeds; w['fees']+=fee; w['realized']+=pnl; w['closed']+=1; w['wins']+=int(pnl>0)
    w['trades'].append(dict(date=utc(t),actif=k,action='VENTE',resultat=round(pnl,4),prix=bid,raison=reason))
    if plus and pnl<0: w['cooldown'][k]=t+21600

def mark(w):
    v=equity(w); w['peak']=max(w['peak'],v); w['dd']=max(w['dd'],1-v/w['peak']); return v

def step(w,feeds,t,plus):
    universe=PAIRS if plus else PAIRS[:3]
    feeds={k:q for k,q in feeds.items() if k in universe}
    for k,q in feeds.items(): w['prices'][k]=q['bid']
    if plus and mark(w)<=w['peak']*.90: w['paused']=True
    sold=set()
    for k,p in list(w['positions'].items()):
        if k not in feeds: continue
        q=feeds[k]; bid=q['bid']; p['peak']=max(p['peak'],bid)
        gain=liquidation(p,bid)/p['cost']-1
        reason=('Protection capital' if w['paused'] else 'Stop prix' if bid<=p['entry']*.97 else 'Stop dynamique' if bid<=p['peak']*.975 else 'Inversion EMA' if q['exit'] else 'Prise de bénéfice nette' if plus and gain>=.05 else None)
        if reason: sell(w,k,bid,t,reason,plus); sold.add(k)
    if plus and mark(w)<=w['peak']*.90: w['paused']=True
    w['reason']='Aucun signal EMA' if not any(q['buy'] for q in feeds.values()) else 'Signal présent'
    if w['paused']: w['reason']='Protection : achats suspendus'
    elif any(k not in feeds for k in w['positions']): w['reason']='Cours de position indisponible : achats suspendus'
    elif len(feeds)<(18 if plus else 3): w['reason']='Données insuffisantes : achats suspendus'
    else:
        ordered=sorted(feeds,key=lambda k:feeds[k]['score'],reverse=True) if plus else universe
        for k in ordered:
            if k not in feeds: continue
            q=feeds[k]
            if len(w['positions'])>=2 or w['cash']<20: w['reason']='Capital ou places disponibles insuffisants'; break
            if k in w['positions'] or k in sold or not q['buy']: continue
            if plus and (q['spread']>MAX_SPREAD or q['volume']<MIN_VOLUME or t<w['cooldown'].get(k,0) or w['entered'].get(k)==q['t']):
                w['reason']='Signal filtré (spread, volume, pause ou doublon)'; continue
            amount=min(w['cash'],equity(w)*.40 if plus else 40.)
            if buy(w,k,q,amount,t): w['reason']='Achat simulé : '+k
    v=mark(w); w['curve'].append([t,round(v,4)]); w['curve']=w['curve'][-3000:]

def save(s,path=FILE):
    path.parent.mkdir(parents=True,exist_ok=True); tmp=path.with_suffix('.tmp')
    with tmp.open('w') as f: json.dump(s,f,allow_nan=False); f.flush(); os.fsync(f.fileno())
    os.replace(tmp,path)

def commit(s,feeds,errors,t,path=FILE):
    x=copy.deepcopy(s)
    step(x['original'],feeds,t,False); step(x['plus'],feeds,t,True)
    x.update(updated=utc(t),errors=errors,feeds=len(feeds),signals=sum(q['buy'] for q in feeds.values()))
    save(x,path); s.clear(); s.update(x)

def engine(s):
    cache={}
    while True:
        errors={}; feeds={}
        target=(int(time.time())//900-1)*900
        for k in PAIRS:
            if cache.get(k,{}).get('t')==target: continue
            try: cache[k]=candle(k)
            except Exception as e: errors[k]=str(e)
        try: ticks=api('Ticker')
        except Exception as e: ticks={}; errors['Ticker']=str(e)
        stamp=time.time(); target=(int(stamp)//900-1)*900
        for k in PAIRS:
            try:
                c=cache[k]
                if c['t']!=target: raise ValueError('Bougie ancienne')
                feeds[k]=dict(c,**quote(ticks[c['key']]))
            except Exception as e: errors.setdefault(k,str(e))
        try:
            with LOCK: commit(s,feeds,errors,stamp)
        except Exception as e:
            with LOCK: s['errors']['sauvegarde']=str(e)
            print(repr(e),flush=True)
        time.sleep(45)

def stats(w):
    v=equity(w)
    return dict(capital=round(v,2),cash=round(w['cash'],2),result=round(v-100,2),realized=round(w['realized'],2),latent=round(v-100-w['realized'],2),fees=round(w['fees'],2),closed=w['closed'],wins=w['wins'],dd=round(w['dd']*100,2),reason=w['reason'],paused=w['paused'],positions=[dict(actif=k,montant=round(p['cost'],2),resultat=round(liquidation(p,w['prices'][k])-p['cost'],2)) for k,p in w['positions'].items()],trades=w['trades'][-30:],curve=w['curve'][-500:])

def snapshot(s):
    with LOCK:
        return dict(started=s['started'],updated=s['updated'],feeds=s['feeds'],signals=s['signals'],errors=s['errors'].copy(),original=stats(s['original']),plus=stats(s['plus']))

PAGE=r'''<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Alpha Trader V1+</title><style>
body{font:16px system-ui;background:#10141e;color:#eef2ff;max-width:760px;margin:auto;padding:16px}h1{color:#8eafff}section,details{background:#202938;border-radius:16px;padding:16px;margin:12px 0}.big{font-size:42px;font-weight:bold}.pos{color:#72dbab}.neg{color:#ff9292}.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}small{color:#b4c0d5}b{display:block;font-size:20px}svg{width:100%;height:auto}pre{white-space:pre-wrap;overflow-wrap:anywhere}summary{cursor:pointer}
</style><h1>ALPHA TRADER V1+</h1><p>Simulation uniquement • 100 € par portefeuille indépendant</p><section id="status">Chargement…</section><section id="main"></section><section id="reference"></section><details><summary>Transactions V1+ et diagnostics</summary><pre id="trades"></pre><pre id="errors"></pre></details><details><summary>Transactions V1 référence</summary><pre id="oldtrades"></pre></details><p><small>Frais hypothétiques 0,8 % par ordre, glissement 0,1 %, cours bid/ask. La référence reprend les signaux V1 sur trois actifs, avec les mêmes coûts que V1+. Les seuils restent expérimentaux. Valorisation possiblement ancienne si une cotation manque. Aucun ordre réel. Aucun rendement garanti.</small></p><script>
const el=x=>document.getElementById(x),f=x=>Number(x).toFixed(2),sign=x=>(x>0?'+':'')+f(x);const stat=(k,v)=>`<div><small>${k}</small><b>${v}</b></div>`;
function render(p,title){const a=p.curve.map(x=>x[1]),lo=Math.min(100,...a),hi=Math.max(100,...a),points=a.map((v,i)=>`${5+310*i/Math.max(1,a.length-1)},${95-80*(v-lo)/Math.max(.01,hi-lo)}`).join(' ');return `<h2>${title}</h2><small>Capital virtuel</small><div class="big">${f(p.capital)} €</div><b class="${p.result<0?'neg':'pos'}">${sign(p.result)} € (${sign(p.result)} %)</b><svg viewBox="0 0 320 105"><polyline fill="none" stroke="${p.result<0?'#ff9292':'#72dbab'}" stroke-width="2" points="${points}"/></svg><div class="grid">${stat('Euros disponibles',f(p.cash)+' €')}${stat('Gains réalisés',sign(p.realized)+' €')}${stat('Gains latents',sign(p.latent)+' €')}${stat('Frais',f(p.fees)+' €')}${stat('Ventes gagnantes',p.wins)}${stat('Ventes non gagnantes',p.closed-p.wins)}${stat('Baisse maximale',f(p.dd)+' %')}${stat('Positions',p.positions.length)}</div><p>${p.reason}</p><p>${p.positions.map(q=>q.actif+' : '+sign(q.resultat)+' €').join(' | ')||'Aucune position'}</p>`}
function trades(p){return p.trades.slice().reverse().map(t=>new Date(t.date).toLocaleString('fr-FR')+' '+t.action+' '+t.actif+' '+(t.action==='ACHAT'?f(t.montant):sign(t.resultat))+' € '+(t.raison||'')).join('\n')||'Aucune transaction'}
async function refresh(){try{const r=await fetch('/data',{cache:'no-store'});if(!r.ok)throw Error();const d=await r.json();el('status').textContent=(!d.updated||Date.now()-Date.parse(d.updated)>180000?'Données anciennes ou en attente':'Simulation active')+' • '+d.feeds+'/24 flux • '+d.signals+' signaux EMA • '+(d.updated?new Date(d.updated).toLocaleString('fr-FR'):'');el('main').innerHTML=render(d.plus,'V1+ — 24 cryptos');el('reference').innerHTML=render(d.original,'V1 référence — 3 cryptos');el('trades').textContent=trades(d.plus);el('oldtrades').textContent=trades(d.original);el('errors').textContent=JSON.stringify(d.errors,null,2)}catch(e){el('status').textContent='Connexion interrompue ; données possiblement anciennes'}}refresh();setInterval(refresh,15000);
</script></html>'''

def self_test():
    assert signal(list(range(100,200)))['buy']; assert not signal(list(range(200,100,-1)))['buy']
    q=dict(bid=100.,ask=100.,volume=1000000.,spread=0.,t=900,buy=True,exit=False,score=.1)
    feeds={k:dict(q) for k in PAIRS}; s=fresh()
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'state.json'; commit(s,feeds,{},1000,path)
        for w in (s['original'],s['plus']): assert len(w['positions'])==2 and equity(w)<100
        before=copy.deepcopy(s); commit(s,feeds,{},1060,path); assert len(s['plus']['trades'])==2
        for z in feeds.values(): z['bid']=90; z['ask']=90
        commit(s,feeds,{},1120,path); assert s['plus']['closed']==2 and s['plus']['realized']<0 and len(s['plus']['cooldown'])==2
        assert json.loads(path.read_text())==s
        before=copy.deepcopy(s); bad=Path(d)/'bad';bad.mkdir()
        try: commit(s,feeds,{},1180,bad)
        except OSError: pass
        else: raise AssertionError('Écriture devait échouer')
        assert s==before
    w=wallet(); assert buy(w,'XBTEUR',q,40,0); v=equity(w);sell(w,'XBTEUR',100,1,'test',True); assert abs(w['cash']-v)<1e-8 and abs(w['cash']-(60+40*(1-FEE)**2*(1-SLIP)/(1+SLIP)))<1e-8
    w=wallet(); badfeeds={k:dict(q,spread=.02) for k in PAIRS}; step(w,badfeeds,1000,True); assert not w['positions']
    step(w,{'XBTEUR':q},1000,True); assert not w['positions']
    assert abs(quote({'a':['100.1'],'b':['100'],'v':['0','2000'],'p':['0','100'],'c':['100']})['volume']-200000)<1e-8
    print('Tests V1+ réussis : EMA, achats/ventes, frais, protections, données manquantes, sauvegarde et rollback.')

def main():
    if '--self-test' in sys.argv: self_test(); return
    ROOT.mkdir(parents=True,exist_ok=True); s=json.loads(FILE.read_text()) if FILE.exists() else fresh()
    if s.get('version')!='v1plus': raise ValueError('Sauvegarde incompatible')
    save(s)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if PASSWORD:
                wanted='Basic '+base64.b64encode(('alpha:'+PASSWORD).encode()).decode()
                if not hmac.compare_digest(self.headers.get('Authorization',''),wanted):
                    self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Alpha"');self.end_headers();return
            if self.path=='/data': body=json.dumps(snapshot(s),allow_nan=False).encode(); typ='application/json'
            elif self.path=='/': body=PAGE.encode();typ='text/html; charset=utf-8'
            else: self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type',typ);self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
        def log_message(self,*args): pass
    threading.Thread(target=engine,args=(s,),daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8080'))),Handler).serve_forever()

if __name__=='__main__': main()
