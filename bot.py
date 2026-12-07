"""Alpha Trader V6.5 — paper trading research only. No private API or real orders."""
import os, json, time, math, threading, urllib.request, tempfile, sys, base64, hmac, copy
from pathlib import Path
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAIRS=('XBTEUR','ETHEUR','SOLEUR','XRPEUR','ADAEUR','DOTEUR','LINKEUR','AVAXEUR','LTCEUR','XDGEUR','ATOMEUR','UNIEUR','AAVEEUR','BCHEUR','XLMEUR','TRXEUR','NEAREUR','SUIEUR','APTEUR','ARBEUR','OPEUR','INJEUR','FILEUR','ALGOEUR')
MIN_VOLUME=100000. # euros sur 24h, seuil de recherche
ALLOCATION=.15 # experimental risk budget; not a guaranteed loss cap
MIN_VALID_TRADES=30
MIN_TRAIN_TRADES=20
MIN_WEEKS=8
STOP=.04
import random, statistics, csv, io, zipfile, re
from urllib.error import HTTPError
MAX_HISTORY=8760
MIN_HISTORY=4320
ARCHIVE_STATUS={}
ARCHIVE_LOCK=threading.Lock()
MAX_SPREAD=.005
METHODS=('cash','hold','trend','breakout','pullback','reversal')
INITIAL=100.; FEE=.008; SLIP=.001
ROOT=Path(os.environ.get('RAILWAY_VOLUME_MOUNT_PATH','/data'))
FILE=ROOT/'alpha_v65.json'; LOCK=threading.RLock()
PASSWORD=os.getenv('DASHBOARD_PASSWORD','')

def utc(t=None):
    return datetime.fromtimestamp(time.time() if t is None else t,timezone.utc).isoformat()

REQUEST_LOCK=threading.Lock()
LAST_REQUEST=0.0

def api(endpoint,pair,extra=''):
    global LAST_REQUEST
    with REQUEST_LOCK:
        time.sleep(max(0,1.05-(time.monotonic()-LAST_REQUEST)))
        LAST_REQUEST=time.monotonic()
    url=f'https://api.kraken.com/0/public/{endpoint}?pair={pair}{extra}'
    with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'AlphaPaper/6.4'}),timeout=15) as f:
        d=json.load(f)
    if d['error']: raise ValueError(str(d['error']))
    values=[v for k,v in d['result'].items() if k!='last']
    if len(values)!=1: raise ValueError('Réponse inattendue')
    return values[0]

def fetch(pair):
    allrows=api('OHLC',pair,'&interval=60')
    partial=float(allrows[-1][4]); raw=allrows[:-1]
    rows=[[int(r[0]),*[float(r[i]) for i in (1,2,3,4,6)]] for r in raw]
    if len(rows)<200 or any(not all(math.isfinite(x) for x in r) or min(r[1:5])<=0 or r[5]<0 or r[2]<max(r[1],r[4]) or r[3]>min(r[1],r[4]) for r in rows):
        raise ValueError('Bougies invalides')
    if any(b[0]-a[0]!=3600 for a,b in zip(rows,rows[1:])): raise ValueError('Bougies manquantes')
    if rows[-1][0] != (int(time.time())//3600-1)*3600: raise ValueError('Bougie ancienne')
    q=api('Ticker',pair); bid=float(q['b'][0]); ask=float(q['a'][0])
    turnover=float(q['v'][1])*float(q['p'][1])
    if not (math.isfinite(bid) and math.isfinite(ask) and 0<bid<=ask and math.isfinite(turnover) and turnover>=0): raise ValueError('Cotation invalide')
    if not math.isfinite(partial) or partial<=0 or abs((ask+bid)/2/partial-1)>.03:
        raise ValueError('Ticker et bougie en cours incohérents')
    return rows,bid,ask,turnover

def features(rows,i):
    if i<96:return None
    r=rows[i]; close=r[4]; prev=rows[i-1][4]
    avg=lambda n:sum(x[4] for x in rows[i-n+1:i+1])/n
    vol=sum(max(x[2]-x[3],abs(x[2]-rows[j-1][4]),abs(x[3]-rows[j-1][4])) for j,x in enumerate(rows[i-13:i+1],i-13))/14/close
    baseline=sum(x[5] for x in rows[i-24:i])/24
    changes=[rows[j][4]-rows[j-1][4] for j in range(i-13,i+1)]
    gains=sum(max(0,x) for x in changes); losses=sum(max(0,-x) for x in changes)
    rsi=100*gains/(gains+losses) if gains+losses else 50.
    recent=[x[4] for x in rows[i-19:i+1]]
    mean=statistics.mean(recent); sd=statistics.pstdev(recent)
    return dict(close=close,prev=prev,fast=avg(12),mid=avg(24),slow=avg(96),atr=vol,vr=r[5]/baseline if baseline>0 else 0.,high=max(x[2] for x in rows[i-24:i]),momentum=close/rows[i-6][4]-1,rsi=rsi,lower=mean-2*sd,upper=mean+2*sd,mean=mean,slope=avg(96)/ (sum(x[4] for x in rows[i-96:i])/96)-1)

def wants(f,name,holding=False):
    if name=='cash':return False
    if name=='hold':return True
    if not f:return False
    c=f['close']; mid=f['mid']; slow=f['slow']; fast=f['fast']
    if holding:
        if name=='reversal':return c<f['mean'] and f['rsi']<65
        return c>slow and fast>mid*.99
    if not (.002<=f['atr']<.045):return False
    if name=='reversal':
        return abs(mid/slow-1)<.025 and f['prev']<f['lower'] and c>f['prev'] and f['rsi']<45 and f['vr']>=1
    if not (c>mid>slow and f['slope']>0 and 45<=f['rsi']<=75):return False
    if name=='trend':return fast>mid and f['momentum']>.003
    if name=='breakout':return c>f['high'] and f['vr']>1.3
    if name=='pullback':return f['prev']<mid*1.005 and c>f['prev'] and c<mid*1.02 and f['vr']>.8
    return False

def portfolio():return dict(cash=INITIAL,qty=0.,cost=0.,entry=0.,pair=None,method=None,fees=0.,realized=0.,closed=0,wins=0,peak=INITIAL,dd=0.,trades=[])

def net(p,bid):return p['qty']*bid*(1-SLIP)*(1-FEE)
def value(p,bid):return p['cash']+net(p,bid)

def mark(p,bid):
    v=value(p,bid);p['peak']=max(p['peak'],v);p['dd']=max(p['dd'],1-v/p['peak']);return v

def buy(p,amount,ask,pair,method,t):
    if not all(math.isfinite(x) for x in (amount,ask)) or ask<=0:raise ValueError('Prix ou montant invalide')
    if p['qty'] or amount<10 or amount>p['cash']+1e-8:return
    fee=amount*FEE;p['qty']=(amount-fee)/(ask*(1+SLIP));p['entry']=ask*(1+SLIP);p['cash']-=amount;p['cost']=amount;p['pair']=pair;p['method']=method;p['fees']+=fee
    p['trades'].append(dict(date=utc(t),action='ACHAT',actif=pair,strat=method,montant=round(amount,4),prix=round(p['entry'],8)))

def sell(p,bid,t,reason):
    if not p['qty']:return
    if not math.isfinite(bid) or bid<=0:raise ValueError('Prix de vente invalide')
    gross=p['qty']*bid*(1-SLIP);fee=gross*FEE;profit=gross-fee-p['cost'];p['cash']+=gross-fee;p['realized']+=profit;p['fees']+=fee;p['closed']+=1;p['wins']+=int(profit>0)
    p['trades'].append(dict(date=utc(t),action='VENTE',actif=p['pair'],strat=p['method'],resultat=round(profit,4),raison=reason,net_pct=100*profit/p['cost'],timestamp=t,prix=bid,montant=p['cost']))
    p.update(qty=0.,cost=0.,entry=0.,pair=None,method=None)

def metrics(p,bid):
    v=value(p,bid);return dict(capital=round(v,4),cash=round(p['cash'],4),rendement=round(v-INITIAL,4),latent=round(v-INITIAL-p['realized'],4),realise=round(p['realized'],4),frais=round(p['fees'],4),drawdown=round(p['dd']*100,3),ventes=p['closed'],gagnantes=p['wins'],position=p['pair'],strategie=p['method'],transactions=p['trades'][-30:])

def historical(rows,fs,start,end,method,spread=.001):
    p=portfolio(); cooldown=0; streak=0; marks=[INITIAL]
    for i in range(start,end):
        # Prior completed candle only; hypothetical execution next open.
        price=rows[i][1]; t=rows[i][0]; bid=price*(1-spread/2);ask=price*(1+spread/2)
        want=wants(fs[i-1],method,bool(p['qty']))
        if p['qty'] and (not want or (method!='hold' and bid<p['entry']*(1-STOP))):
            sell(p,bid,t,'Signal/stop horaire')
            if p['trades'][-1]['net_pct']<0:
                streak+=1;cooldown=t+(86400 if streak>=2 else 21600)
            else:streak=0
        elif not p['qty'] and want and i<end-1 and t>=cooldown:buy(p,p['cash'] if method=='hold' else p['cash']*ALLOCATION,ask,'TEST',method,t)
        marks.append(mark(p,rows[i][4]*(1-spread/2)))
    sell(p,rows[end-1][4]*(1-spread/2),rows[end-1][0]+3600,'Fin du test');marks.append(mark(p,0.))
    out=metrics(p,0.);out['marks']=marks;out['closed_returns']=[(t['timestamp'],t['net_pct']) for t in p['trades'] if t['action']=='VENTE'];return out

def expectancy(trades):
    # Descriptive weekly-block bootstrap. Not a guarantee or a formal corrected test.
    vals=[r for _,r in trades]; groups={}
    for t,r in trades:groups.setdefault(int(t)//604800,[]).append(r)
    blocks=list(groups.values()); n=len(vals)
    mean=statistics.mean(vals) if vals else None
    lower=None
    if len(blocks)>=MIN_WEEKS and n>=MIN_VALID_TRADES:
        rng=random.Random(631); estimates=[]
        for _ in range(1000):
            drawn=[x for _ in blocks for x in rng.choice(blocks)]
            estimates.append(statistics.mean(drawn))
        lower=sorted(estimates)[49]
    return dict(n=n,semaines=len(blocks),moyenne=mean,borne=lower,taux_gagnant=100*sum(x>0 for x in vals)/n if n else None)

def qualifies(train,valid,stressed):
    return (train['n']>=MIN_TRAIN_TRADES and train['moyenne']>0
            and valid['n']>=MIN_VALID_TRADES and valid['moyenne']>0
            and stressed['borne'] is not None and stressed['borne']>0)

def segments(rows):
    start=0
    for i in range(1,len(rows)):
        if rows[i][0]-rows[i-1][0]!=3600:
            yield start,i
            start=i
    if rows:yield start,len(rows)

def research(rows):
    # Indicators restart after every gap; no simulated order crosses a gap.
    fs=[None]*len(rows)
    blocks=list(segments(rows))
    for a,b in blocks:
        block=rows[a:b]
        for i in range(96,len(block)):fs[a+i]=features(block,i)
    start=97;n=len(rows)-start;mid=start+n//2
    cuts=[start,mid,mid+(len(rows)-mid)//2,len(rows)]
    def run_window(a,b,m,spread):
        parts=[]
        for x,y in blocks:
            l=max(a,x+97);r=min(b,y)
            if r-l>=2:parts.append(historical(rows,fs,l,r,m,spread))
        # Each contiguous segment has its own 100 EUR starting balance.
        # Compound net returns across segments; no exposure across missing data.
        capital=INITIAL;peak=INITIAL;dd=0.;fees=0.;wins=0;closed=0;rets=[]
        for z in parts:
            base=capital
            for m in z['marks']:
                v=base*m/INITIAL;peak=max(peak,v);dd=max(dd,1-v/peak)
            fees+=z['frais']*base/INITIAL
            capital=base*z['marks'][-1]/INITIAL
            closed+=z['ventes'];wins+=z['gagnantes'];rets+=z['closed_returns']
        return dict(capital=capital,rendement=capital-INITIAL,drawdown=100*dd,ventes=closed,gagnantes=wins,frais=fees,closed_returns=rets)
    windows=[{m:run_window(a,b,m,.001) for m in METHODS} for a,b in zip(cuts,cuts[1:])]
    stress=[{m:run_window(a,b,m,.005) for m in METHODS} for a,b in zip(cuts,cuts[1:])]
    train={m:expectancy(stress[0][m]['closed_returns']) for m in METHODS[2:]}
    ranked=[m for m,x in train.items() if x['n']>=MIN_TRAIN_TRADES and x['moyenne']>0]
    chosen=max(ranked,key=lambda m:train[m]['moyenne'],default=None)
    report={};eligible=[]
    for m in METHODS[2:]:
        v=expectancy([t for w in windows[1:] for t in w[m]['closed_returns']]);z=expectancy([t for w in stress[1:] for t in w[m]['closed_returns']])
        reasons=[]
        if len(rows)<MIN_HISTORY:reasons.append('Historique inférieur à 180 jours de bougies')
        if m!=chosen:reasons.append('Non retenue en sélection')
        if train[m]['n']<MIN_TRAIN_TRADES:reasons.append('Moins de 20 ventes en sélection')
        if train[m]['moyenne'] is None or train[m]['moyenne']<=0:reasons.append('Espérance de sélection non positive')
        if v['n']<MIN_VALID_TRADES or z['n']<MIN_VALID_TRADES:reasons.append('Moins de 30 ventes en validation ou sous stress')
        if z['semaines']<MIN_WEEKS:reasons.append('Moins de 8 semaines de ventes sous stress')
        if v['moyenne'] is None or v['moyenne']<=0:reasons.append('Espérance de validation non positive')
        if z['borne'] is None or z['borne']<=0:reasons.append('Borne statistique sous stress non positive ou indisponible')
        if not all(w[m]['rendement']>0 and w[m]['drawdown']<=10 for w in stress[1:]):reasons.append('Rendement ou baisse maximale insuffisants sous stress')
        report[m]=dict(train=train[m],validation=v,stress=z,refus=reasons)
        if not reasons:eligible.append(m)
    for w in windows+stress:
        for x in w.values():x.pop('closed_returns',None)
    return dict(bougies=len(rows),jours=len(rows)/24,segments=len(blocks),debut=utc(rows[start][0]),separation=utc(rows[mid][0]),fin=utc(rows[-1][0]+3600),fenetres=windows,stress=stress,admissibles=eligible,expectancy=report,chosen=chosen)

def fresh():return dict(version=65,started=utc(),main=portfolio(),pairs={},errors={},updated=None,paused=False,last=None,curve=[],cooldowns={},loss_streak={},day=None,day_start=INITIAL,day_pause=False,decision='En attente des données')

def save(s,path=FILE):
    path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix('.tmp')
    with tmp.open('w',encoding='utf-8') as f:json.dump(s,f,allow_nan=False);f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)

def import_history(pair, root=ROOT, before=None):
    path=root/'history'/(pair+'_60.csv')
    if not path.exists():return []
    rows=[]
    with path.open(encoding='utf-8-sig',newline='') as f:
        for r in csv.reader(f):
            if len(r)!=7:raise ValueError('CSV OHLCVT invalide')
            t=int(r[0]);a=[t,*map(float,r[1:6])]
            if (t%3600 or not all(math.isfinite(x) for x in a) or min(a[1:5])<=0 or a[5]<0 or a[2]<max(a[1],a[4]) or a[3]>min(a[1],a[4])):raise ValueError('Historique invalide')
            if before is None or t<before:rows.append(a)
    return sorted({r[0]:r for r in rows}.values())[-MAX_HISTORY:]

class RangeZip(io.RawIOBase):
    def __init__(self,url):
        self.url=url;self.pos=0;self.size=0;self.used=0
        self._get(0,0)
    def _get(self,a,b):
        if b<a:return b''
        if self.used+b-a+1>32*1024*1024:raise OSError('Budget téléchargement archive dépassé')
        req=urllib.request.Request(self.url,headers={'Range':f'bytes={a}-{b}','Accept-Encoding':'identity','User-Agent':'AlphaPaper/6.4'})
        with urllib.request.urlopen(req,timeout=20) as r:
            match=re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',r.headers.get('Content-Range',''))
            if r.status!=206 or not match or int(match[1])!=a or int(match[2])!=b:raise OSError('Archive: accès partiel HTTP indisponible')
            size=int(match[3]);data=r.read(b-a+2)
            if len(data)!=b-a+1 or (self.size and size!=self.size):raise OSError('Archive: taille incohérente')
            self.size=size;self.used+=len(data);return data
    def readable(self):return True
    def seekable(self):return True
    def tell(self):return self.pos
    def seek(self,offset,whence=0):
        pos=offset if whence==0 else self.pos+offset if whence==1 else self.size+offset
        if pos<0:raise OSError('Position négative')
        self.pos=pos;return pos
    def read(self,n=-1):
        n=min(self.size-self.pos,n if n>=0 else self.size)
        if n<=0:return b''
        data=self._get(self.pos,self.pos+n-1);self.pos+=len(data);return data

def archive_pair(name):
    base=Path(name).name.upper()
    if not base.endswith('_60.CSV'):return None
    base=base[:-7].replace('-','').replace('_','')
    aliases={'XXBTZEUR':'XBTEUR','BTCEUR':'XBTEUR','XETHZEUR':'ETHEUR','XXDGZEUR':'XDGEUR','DOGEEUR':'XDGEUR','XXRPZEUR':'XRPEUR','XLTCZEUR':'LTCEUR','XXLMZEUR':'XLMEUR'}
    return aliases.get(base,base) if aliases.get(base,base) in PAIRS else None

def archive_worker():
    # Fixed, documented official sources; no paid service or credential.
    # Range only: never download multi-GB archives to the Railway volume.
    if os.getenv('AUTO_HISTORY','1')=='0':return
    folder=ROOT/'history';folder.mkdir(parents=True,exist_ok=True)
    for quarter in ('2026Q3','2026Q2','2026Q1'):
        marker=folder/(quarter+'.done')
        if marker.exists():
            with ARCHIVE_LOCK:ARCHIVE_STATUS[quarter]='Déjà importée'
            continue
        try:
            with ARCHIVE_LOCK:ARCHIVE_STATUS[quarter]='Import en cours'
            url='https://assets.kraken.com/marketing/institutions/Kraken_OHLCVT_'+quarter+'.zip'
            with RangeZip(url) as remote,zipfile.ZipFile(remote) as z:
                count=0
                for item in z.infolist():
                    pair=archive_pair(item.filename)
                    if not pair or item.file_size>4*1024*1024:continue
                    with z.open(item) as raw:
                        text=raw.read(4*1024*1024+1).decode('utf-8-sig')
                    if len(text)>4*1024*1024:raise ValueError('CSV trop volumineux')
                    entries={}
                    for row in csv.reader(io.StringIO(text)):
                        if len(row)!=7:raise ValueError('CSV Kraken inattendu')
                        t=int(row[0]);vals=list(map(float,row[1:6]))
                        if t%3600 or not all(math.isfinite(x) for x in vals) or min(vals[:4])<=0 or vals[4]<0 or vals[1]<max(vals[0],vals[3]) or vals[2]>min(vals[0],vals[3]):raise ValueError('Bougie archive invalide')
                        entries[t]=row
                    path=folder/(pair+'_60.csv')
                    if path.exists():
                        with path.open(newline='',encoding='utf-8-sig') as f:
                            for row in csv.reader(f):entries[int(row[0])]=row
                    tmp=path.with_suffix('.tmp')
                    with tmp.open('w',newline='',encoding='utf-8') as f:csv.writer(f).writerows(entries[t] for t in sorted(entries)[-MAX_HISTORY:])
                    os.replace(tmp,path);count+=1
                if not count:raise ValueError('Aucune paire horaire reconnue')
            marker.write_text(str(count))
            with ARCHIVE_LOCK:ARCHIVE_STATUS[quarter]=f'{count} fichiers importés'
        except Exception as e:
            with ARCHIVE_LOCK:ARCHIVE_STATUS[quarter]='Échec import : '+str(e)
            print('Archives',quarter,repr(e),flush=True)
        time.sleep(2)

def experimental_state():
    return dict(p=portfolio(),last=None,entry_time=None,cooldowns={},day=None,day_start=INITIAL,day_pause=False,paused=False,decision='En attente des données',curve=[])

def experimental_signal(rows):
    # Closed candles only. Heuristic for research, not a calibrated forecast.
    if len(rows)<97:return None
    f=features(rows,len(rows)-1)
    c=f['close']; r1=c/rows[-2][4]-1; r3=c/rows[-4][4]-1
    if not .001<=f['atr']<=.05:return None
    if r1>.002 and r3>.004 and c>f['fast'] and f['vr']>=.6:
        return ('Momentum expérimental',r3+0.5*r1)
    if r1>.004 and c>f['prev'] and 25<=f['rsi']<=55 and f['vr']>=.8:
        return ('Rebond expérimental',r1)
    return None

def experimental_cycle(s,feeds,stamp):
    e=s.setdefault('experimental',experimental_state());p=e['p'];pair=p['pair']
    q=s['pairs'].get(pair,{});bid=q.get('bid',0.)
    if p['qty'] and not bid:
        e['decision']='Cotation de la position indisponible';return
    v=mark(p,bid);day=utc(stamp)[:10]
    if e['day']!=day:
        e['day']=day;e['day_start']=e['curve'][-1][1] if e['curve'] else INITIAL;e['day_pause']=False
    if v<=e['day_start']*.97:e['day_pause']=True
    if v<=p['peak']*.90:e['paused']=True
    sold=False
    if p['qty'] and pair in feeds:
        gain=net(p,bid)/p['cost']-1
        reason=None
        if e['paused'] or e['day_pause']:reason='Protection du portefeuille'
        elif gain<=-.035:reason='Stop net expérimental'
        elif gain>=.03:reason='Objectif net expérimental'
        elif stamp-(e['entry_time'] or stamp)>=86400:reason='Durée maximale 24 h'
        if reason:
            sell(p,bid,stamp,reason);sold=True;e['entry_time']=None
            if p['trades'][-1]['net_pct']<0:e['cooldowns'][pair]=stamp+21600
    e['decision']='Aucun signal expérimental'
    if e['paused'] or e['day_pause']:e['decision']='Protection active — achats suspendus'
    elif p['qty']:e['decision']='Position expérimentale : '+p['pair'] if pair in feeds else 'Position ouverte : cotation non actualisée'
    elif len(feeds)<math.ceil(len(PAIRS)*.75) or len({r[-1][0] for r,b,a,v in feeds.values()})!=1:
        e['decision']='Flux insuffisants ou désynchronisés'
    else:
        t=next(iter(feeds.values()))[0][-1][0]
        if e['last']==t:e['decision']='Attente de la prochaine bougie horaire'
        else:
            e['last']=t
            if not sold:
                candidates=[]
                for k,(rows,b,a,turnover) in feeds.items():
                    if k in s['errors'] or stamp<e['cooldowns'].get(k,0):continue
                    if turnover<MIN_VOLUME or (a-b)/((a+b)/2)>MAX_SPREAD:continue
                    sig=experimental_signal(rows)
                    if sig:candidates.append((sig[1],k,sig[0]))
                if candidates:
                    _,k,n=max(candidates)
                    buy(p,p['cash']*.20,feeds[k][2],k,n,stamp)
                    if p['qty']:
                        e['entry_time']=stamp;e['decision']='Achat expérimental : '+k+' / '+n
    v=mark(p,s['pairs'].get(p['pair'],{}).get('bid',0.))
    e['curve'].append([stamp,round(v,4)]);e['curve']=e['curve'][-10000:]

def experimental_snapshot(s):
    e=s.get('experimental') or experimental_state();p=e['p']
    z=metrics(p,s['pairs'].get(p['pair'],{}).get('bid',0.))
    returns=[t['net_pct'] for t in p['trades'] if t['action']=='VENTE']
    z.update(decision=e['decision'],mean_net=statistics.mean(returns) if returns else None,curve=e['curve'][-500:])
    return z

def cycle(s,feeds,errors,stamp):
    # Partial data: keep last marks for display, no new entries; available positions may be exited.
    s['errors']=dict(errors); s['updated']=utc(stamp); s['decision']='Aucun signal admissible'
    for pair,(rows,bid,ask,turnover) in feeds.items():
        if pair not in s['pairs']:
            try: initial_rows=import_history(pair,before=rows[0][0])
            except (OSError,ValueError) as e:
                initial_rows=[];print(pair,'CSV ignoré:',str(e),flush=True)
            s['pairs'][pair]=dict(last=None,rows=initial_rows,test=None,shadow={n:portfolio() for n in METHODS},gaps=0)
        q=s['pairs'][pair]
        q.update(bid=bid,ask=ask,quote=stamp,turnover=turnover,feature=features(rows,len(rows)-1))
        t=rows[-1][0];new=q['last']!=t
        source=ROOT/'history'/(pair+'_60.csv')
        revision=source.stat().st_mtime_ns if source.exists() else 0
        if new or q.get('history_revision')!=revision:
            if q['last'] is not None and t<q['last']:raise ValueError('Horodatage inversé')
            if q['last'] is not None:q['gaps']+=max(0,(t-q['last'])//3600-1)
            # Keep disjoint history segments; never fill missing candles artificially.
            try:imported=import_history(pair,before=t+3600)
            except (OSError,ValueError) as e:
                imported=[];s['errors'][pair]='Archive locale invalide : '+str(e)
            merged={r[0]:r for r in imported};merged.update({r[0]:r for r in q['rows']});merged.update({r[0]:r for r in rows})
            q['rows']=sorted(merged.values())[-MAX_HISTORY:];q['test']=research(q['rows']);q['last']=t;q['history_revision']=revision
        spread=(ask-bid)/((ask+bid)/2)
        for n,p in q['shadow'].items():
            if p['qty'] and ((new and not wants(q['feature'],n,True)) or (n!='hold' and bid<p['entry']*(1-STOP))):sell(p,bid,stamp,'Signal/stop')
            elif new and not p['qty'] and spread<=MAX_SPREAD and turnover>=MIN_VOLUME and wants(q['feature'],n):buy(p,p['cash'] if n=='hold' else p['cash']*ALLOCATION,ask,pair,n,stamp)
            mark(p,bid)
    p=s['main'];pair=p['pair'];q=s['pairs'].get(pair,{});bid=q.get('bid',0.);sold=False
    if p['qty'] and pair in feeds:
        if not wants(q['feature'],p['method'],True) or bid<p['entry']*(1-STOP):
            sell(p,bid,stamp,'Signal/stop');sold=True
    v=mark(p,bid)
    day=utc(stamp)[:10]
    if s['day']!=day:s['day']=day;s['day_start']=s['curve'][-1][1] if s['curve'] else INITIAL;s['day_pause']=False
    if v<=s['day_start']*.97:s['day_pause']=True
    if v<=p['peak']*.90:s['paused']=True
    if (s['paused'] or s['day_pause']) and p['qty'] and pair in feeds:sell(p,bid,stamp,'Limite de baisse');sold=True
    if sold:
        if p['trades'][-1]['net_pct']<0:
            s['loss_streak'][pair]=s['loss_streak'].get(pair,0)+1
            s['cooldowns'][pair]=stamp+(86400 if s['loss_streak'][pair]>=2 else 21600)
        else:s['loss_streak'][pair]=0
    # At least 75% of candidates must return usable quotes; individual failed pairs are excluded.
    complete=len(feeds)>=math.ceil(len(PAIRS)*.75)
    synchronized=complete and len({r[-1][0] for r,b,a,v in feeds.values()})==1
    if not synchronized:s['decision']='Données incomplètes ou désynchronisées'
    if s['paused']:s['decision']='Limite de baisse atteinte'
    if synchronized:
        t=next(iter(feeds.values()))[0][-1][0]
        if s['last']!=t:
            s['last']=t
            if not p['qty'] and not s['paused'] and not s['day_pause'] and not sold:
                candidates=[]
                for pair in feeds:
                    if pair in s['errors'] or stamp<s['cooldowns'].get(pair,0):continue
                    q=s['pairs'][pair];f=q['feature'];spread=(q['ask']-q['bid'])/((q['ask']+q['bid'])/2)
                    if spread>MAX_SPREAD or q['turnover']<MIN_VOLUME:continue
                    for n in q['test']['admissibles']:
                        if wants(f,n):
                            score=q['test']['expectancy'][n]['stress']['borne']
                            candidates.append((score,pair,n))
                if candidates:
                    _,pair,n=max(candidates);q=s['pairs'][pair];buy(p,p['cash']*ALLOCATION,q['ask'],pair,n,stamp)
                    if p['qty']:s['decision']='Entrée simulée : '+pair+' / '+n
                else:s['decision']='Aucun signal admissible après frais, volume et spread'
        elif not s['paused']:s['decision']='Attente de la prochaine bougie horaire'
    if s['day_pause']:s['decision']='Pause journalière après baisse de 3 %'
    if p['qty'] and not s['paused'] and not s['day_pause']:s['decision']='Position simulée ouverte : '+p['pair']
    bid=s['pairs'].get(p['pair'],{}).get('bid',0.);v=mark(p,bid)
    s['diagnostic']=dict(loaded=sum(len(q['rows'])>=MIN_HISTORY for q in s['pairs'].values()),admissibles=sum(len(q['test']['admissibles']) for q in s['pairs'].values() if q.get('test')),max_days=max((len(q['rows'])/24 for q in s['pairs'].values()),default=0))
    s['curve'].append([stamp,round(v,4)]);s['curve']=s['curve'][-10000:]
    experimental_cycle(s,feeds,stamp)

def snapshot(s):
    with LOCK:
        p=s['main'];bid=s['pairs'].get(p['pair'],{}).get('bid',0.)
        old={}
        for v in (2,3,6,61,62,63,64):
            try:
                a=json.loads((ROOT/f'alpha_v{v}.json').read_text());old[str(v)]={'conserve':True,'realise':a.get('realized',a.get('main',{}).get('realized'))}
            except (OSError,ValueError):old[str(v)]={'conserve':False}
        return dict(experimental=experimental_snapshot(s),diagnostic=s.get('diagnostic',{}),imports=dict(ARCHIVE_STATUS),univers=list(PAIRS),main=metrics(p,bid),started=s['started'],updated=s['updated'],errors=s['errors'].copy(),paused=s['paused'],decision=s['decision'],curve=s['curve'][-500:],archives=old,pairs={k:dict(test=q['test'],gaps=q['gaps'],turnover=q['turnover'],quote=utc(q['quote']),spread=round(100*(q['ask']-q['bid'])/((q['ask']+q['bid'])/2),3),shadow={n:metrics(z,q['bid']) for n,z in q['shadow'].items()}) for k,q in s['pairs'].items()})

def commit_cycle(s,feeds,errors,stamp,path=FILE):
    # Only publish a complete cycle after durable save; failed cycles cannot create phantom trades.
    candidate=copy.deepcopy(s)
    cycle(candidate,feeds,errors,stamp)
    save(candidate,path)
    s.clear();s.update(candidate)

def engine(s):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    # 4 workers, staggered starts; each pair OHLC + ticker. A late quote is discarded.
    def work(pair):
        result=fetch(pair)
        return result,time.time()
    while True:
        feeds={};errors={};timestamps={}
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs={}
            for pair in PAIRS:
                jobs[pool.submit(work,pair)]=pair
                time.sleep(1.05)
            for future in as_completed(jobs):
                pair=jobs[future]
                try:feeds[pair],timestamps[pair]=future.result()
                except Exception as e:errors[pair]=str(e);print(pair,repr(e),flush=True)
        stamp=time.time()
        for pair in list(feeds):
            if stamp-timestamps[pair]>75 or feeds[pair][0][-1][0]!=(int(stamp)//3600-1)*3600:
                errors[pair]='Collecte trop lente ou bougie dépassée';del feeds[pair]
        try:
            with LOCK:commit_cycle(s,feeds,errors,stamp)
        except Exception as e:
            with LOCK:s['errors']['moteur']=str(e)
            print(repr(e),flush=True)
        time.sleep(60)

PAGE=r'''<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Alpha Trader V6.5</title><style>
body{font:16px system-ui;background:#10141e;color:#eef2ff;padding:16px;max-width:780px;margin:auto}h1{color:#8eafff;font-size:30px}section,details{background:#202938;border-radius:16px;padding:16px;margin:12px 0}small{color:#b4c0d5}.big{font-size:44px;font-weight:700}.pos{color:#72dbab}.neg{color:#ff9292}.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}b{display:block;font-size:21px}svg{width:100%;height:auto}table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:7px 3px;text-align:right;border-bottom:1px solid #475569}td:first-child,th:first-child{text-align:left}summary{cursor:pointer;font-weight:600}pre{white-space:pre-wrap;overflow-wrap:anywhere}select{font:inherit}</style>
<h1>ALPHA TRADER V6.5</h1><p>Simulation uniquement · aucun ordre réel</p><section><small>Portefeuille offensif expérimental — indépendant · départ 100 €</small><div class="big" id="expCapital">—</div><b id="expResult"></b><p id="expDecision"></p><div class="grid" id="expStats"></div><h3>Transactions expérimentales</h3><div id="expTrades"></div><small>Signaux horaires non validés statistiquement. Aucun rendement garanti. Ne pas additionner les deux portefeuilles.</small></section><section><small>Capital du portefeuille prudent · départ 100 €</small><div class="big" id="capital">—</div><b id="result"></b><p id="status">Chargement…</p><p id="decision"></p><p id="diagnostic"></p><p id="imports"></p><svg id="chart" viewBox="0 0 320 110" aria-label="Évolution du capital"></svg><small id="range"></small></section><section class="grid" id="stats"></section><section><h3>Position ouverte</h3><div id="position"></div></section><section><h3>Dernières transactions</h3><div id="trades"></div></section><details><summary>Analyses avancées et stratégies de comparaison</summary><p>Portefeuilles de recherche distincts, non cumulés au solde principal.</p><select id="pair"><option>XBTEUR</option></select><div id="research"></div></details><details><summary>Archives et limites</summary><p id="archives"></p><p>Frais hypothétiques taker de 0,8 % par ordre, glissement 0,1 %. Tests historiques sur bougies horaires, spread historique supposé 0,1 %, stress à 0,5 %. Sélection sur la première moitié, contrôle sur la seconde : 20 ventes minimum en sélection, 30 en validation et 8 semaines de sorties sous stress. Borne bootstrap indicative positive exigée. Pause après perte et limite journalière expérimentales. Filtre de volume 100 000 € sur 24h. Minimum 180 jours de bougies ; les périodes disjointes sont testées séparément. Les archives officielles Q1–Q3 2026 peuvent être importées automatiquement si le serveur accepte les requêtes HTTP partielles. Les manques ne sont pas comblés. Ces seuils sont expérimentaux, aucune validation indépendante après sélection. Tests recalculés sur fenêtres mobiles : biais de sélection et dépendance possibles. Aucune preuve de rentabilité. Le portefeuille principal peut rester entièrement en euros. Baisse maximale cible de 10 % : non garantie.</p></details><script>
const el=x=>document.getElementById(x),f=x=>Number(x).toFixed(2),sign=x=>(x>0?'+':'')+f(x),names={cash:'Euros',hold:'Conservation',trend:'Tendance',breakout:'Cassure',pullback:'Repli',reversal:'Retour à la moyenne'};let last;
const stat=(n,v)=>`<div><small>${n}</small><b>${v}</b></div>`;function table(d){return '<table><tr><th>Stratégie</th><th>Résultat</th><th>Baisse max.</th><th>Ventes</th></tr>'+Object.entries(d).map(([k,v])=>`<tr><td>${names[k]}</td><td class="${v.rendement<0?'neg':'pos'}">${sign(v.rendement)} %</td><td>${f(v.drawdown)} %</td><td>${v.ventes}</td></tr>`).join('')+'</table>'}
function render(){const d=last;if(!d)return;const e=d.experimental;if(e){el('expCapital').textContent=f(e.capital)+' €';el('expResult').textContent=sign(e.rendement)+' € ('+sign(e.rendement)+' %)';el('expResult').className=e.rendement<0?'neg':'pos';el('expDecision').textContent=e.decision;el('expStats').innerHTML=stat('Euros disponibles',f(e.cash)+' €')+stat('Frais simulés',f(e.frais)+' €')+stat('Ventes gagnantes',e.gagnantes)+stat('Ventes non gagnantes',e.ventes-e.gagnantes)+stat('Position',e.position||'Aucune')+stat('Moyenne nette par vente',e.mean_net===null?'—':sign(e.mean_net)+' %');el('expTrades').textContent='';for(const t of [...e.transactions].reverse()){const row=document.createElement('p');row.textContent=new Date(t.date).toLocaleString('fr-FR')+' · '+t.action+' '+t.actif+' · '+(t.action==='ACHAT'?f(t.montant)+' €':sign(t.resultat)+' € · '+t.raison);el('expTrades').append(row)}if(!e.transactions.length)el('expTrades').textContent='Aucune transaction';}const p=d.main;el('capital').textContent=f(p.capital)+' €';el('result').textContent=sign(p.rendement)+' € ('+sign(p.rendement)+' %)';el('result').className=p.rendement<0?'neg':'pos';const stale=!d.updated||Date.now()-Date.parse(d.updated)>180000;el('status').textContent=(stale?'Données anciennes ou en attente':d.paused?'Protection activée — achats suspendus':'Simulation active')+' · '+(d.updated?new Date(d.updated).toLocaleString('fr-FR'):'');el('decision').textContent=d.decision+' · '+(d.updated?d.univers.length-Object.keys(d.errors).filter(k=>d.univers.includes(k)).length:0)+' / '+d.univers.length+' flux sans erreur · '+Object.keys(d.errors).length+' erreurs';const diag=d.diagnostic||{};el('diagnostic').textContent='Historique ≥180 jours : '+(diag.loaded||0)+' / '+d.univers.length+' · stratégies admissibles : '+(diag.admissibles||0)+' · max '+f(diag.max_days||0)+' jours';el('imports').textContent=Object.entries(d.imports||{}).map(([k,v])=>k+' : '+v).join(' | ');const sel=el('pair');if(sel.options.length!==d.univers.length){const prior=sel.value;sel.replaceChildren(...d.univers.map(k=>new Option(k,k)));sel.value=prior||d.univers[0];}el('stats').innerHTML=stat('Euros disponibles',f(p.cash)+' €')+stat('Gains réalisés',sign(p.realise)+' €')+stat('Gains latents',sign(p.latent)+' €')+stat('Frais payés simulés',f(p.frais)+' €')+stat('Ventes gagnantes',p.gagnantes)+stat('Ventes perdantes ou nulles',p.ventes-p.gagnantes)+stat('Baisse maximale',f(p.drawdown)+' %')+stat('Taux de réussite',p.ventes?f(100*p.gagnantes/p.ventes)+' %':'—');el('position').textContent=p.position?p.position+' · '+names[p.strategie]:'Aucune — capital en euros';el('trades').textContent='';for(const t of [...p.transactions].reverse()){const row=document.createElement('p');row.textContent=new Date(t.date).toLocaleString('fr-FR')+' · '+t.action+' '+t.actif+' · '+(t.action==='ACHAT'?f(t.montant):sign(t.resultat))+' €'+(t.action==='VENTE'?' · '+f(t.net_pct)+' % · '+t.raison:'');el('trades').append(row)}if(!p.transactions.length)el('trades').textContent='Aucune transaction';const a=d.curve.map(x=>x[1]);const lo=Math.min(100,...a),hi=Math.max(100,...a);el('range').textContent=a.length?f(lo)+' € — '+f(hi)+' € (fenêtre affichée)':'';el('chart').innerHTML=a.length>1?`<polyline fill="none" stroke="${p.rendement<0?'#ff9292':'#72dbab'}" stroke-width="2" points="${a.map((v,i)=>`${5+310*i/(a.length-1)},${95-80*(v-lo)/Math.max(.01,hi-lo)}`).join(' ')}"/>`:'';const q=d.pairs[el('pair').value];el('research').innerHTML=q&&q.test?'<h3>Simulation parallèle</h3>'+table(q.shadow)+'<h3>Historique : fenêtre 1</h3>'+table(q.test.fenetres[0])+'<h3>Historique : fenêtre 2</h3>'+table(q.test.fenetres[1])+'<h3>Historique : fenêtre 3</h3>'+table(q.test.fenetres[2])+'<h3>Stress spread : fenêtre 3</h3>'+table(q.test.stress[2])+'<h3>Espérance nette par transaction (validation)</h3>'+Object.entries(q.test.expectancy).map(([k,x])=>'<p>'+names[k]+' : '+x.validation.n+' ventes ; moyenne '+(x.validation.moyenne===null?'—':sign(x.validation.moyenne)+' %')+' ; borne sous stress '+(x.stress.borne===null?'données insuffisantes':sign(x.stress.borne)+' %')+' ; '+x.stress.semaines+' semaines · '+x.refus.join(' ; ')+'</p>').join('')+'<p>Stratégies admissibles : '+(q.test.admissibles.map(n=>names[n]).join(', ')||'aucune')+'</p><p>'+q.test.bougies+' bougies / '+f(q.test.jours)+' jours / '+q.test.segments+' segments · spread actuel '+f(q.spread)+' % · volume 24h : '+f(q.turnover)+' € · bougies manquées : '+q.gaps+'</p>':'Données en attente';el('archives').textContent='V2 : '+(d.archives['2'].conserve?'conservée':'non trouvée')+' · V3 : '+(d.archives['3'].conserve?'conservée':'non trouvée')+' · V6 : '+(d.archives['6'].conserve?'conservée':'non trouvée')+' · V6.1 : '+(d.archives['61'].conserve?'conservée':'non trouvée')+' · V6.2 : '+(d.archives['62'].conserve?'conservée':'non trouvée')+' · V6.3 : '+(d.archives['63'].conserve?'conservée':'non trouvée')+'. V6.4 : '+(d.archives['64'].conserve?'conservée':'non trouvée')+' · Solde prudent repris si sauvegarde disponible.'}
async function refresh(){try{const r=await fetch('/data',{cache:'no-store'});if(!r.ok)throw Error();last=await r.json();render()}catch(e){el('status').textContent='Connexion interrompue : chiffres potentiellement anciens'}}el('pair').onchange=render;refresh();setInterval(refresh,15000);
</script></html>'''

def self_test():
    p=portfolio();buy(p,35,100,'XBTEUR','trend',0);assert p['cash']==65;v=value(p,100);sell(p,100,1,'test');assert abs(p['cash']-v)<1e-9 and p['realized']<0
    rows=[[i*3600,100+i*.2,101+i*.2,99+i*.2,100+i*.2,10.] for i in range(250)]
    r=research(rows);assert all(w['cash']['rendement']==0 for w in r['fenetres']);assert all(w['hold']['rendement']>0 for w in r['fenetres'])
    s=fresh();feeds={k:(rows,149.7,149.8,1000000.) for k in PAIRS};cycle(s,feeds,{},900001);assert 0<=s['main']['cash']<=100 # synthetic trend may qualify under exploratory gate
    n=len(s['pairs']['XBTEUR']['shadow']['hold']['trades']);cycle(s,feeds,{},900061);assert len(s['pairs']['XBTEUR']['shadow']['hold']['trades'])==n
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'state.json';save(s,path);assert json.loads(path.read_text())==s
    # Round-trip cost, future-data leakage, missing feeds, atomic rollback and reload.
    p=portfolio();buy(p,100,100,'XBTEUR','trend',0);sell(p,100,1,'test')
    assert abs(p['cash']-100*(1-FEE)**2*(1-SLIP)/(1+SLIP))<1e-9
    assert len(r['fenetres'])==3 and len(r['stress'])==3
    fs=[features(rows,i) for i in range(len(rows))]
    changed=copy.deepcopy(rows);changed[-1][4]*=10
    assert fs[:-1]==[features(changed,i) for i in range(len(rows)-1)]
    s=fresh();cycle(s,{'XBTEUR':feeds['XBTEUR']},{'ETHEUR':'test'},900001)
    assert s['main']['cash']==100 and s['errors'] and 'incomplètes' in s['decision']
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'state.json';before=copy.deepcopy(s)
        # Explicitly force failed write via directory target.
        bad=Path(d)/'directory';bad.mkdir();before=copy.deepcopy(s)
        try:commit_cycle(s,feeds,{},900061,bad)
        except OSError:pass
        else:raise AssertionError('Expected write failure')
        assert s==before
        commit_cycle(s,feeds,{},900061,path);assert json.loads(path.read_text())==s
    positive=[(i*604800+j*3600,2.) for i in range(10) for j in range(4)]
    negative=[(t,-x) for t,x in positive]
    assert expectancy(positive)['borne']==2 and expectancy(negative)['borne']==-2
    assert expectancy(positive[:3])['borne'] is None
    assert not qualifies(expectancy(positive),expectancy(positive),expectancy(negative))
    assert qualifies(expectancy(positive),expectancy(positive),expectancy(positive))
    assert not research(rows)['admissibles']
    s=fresh();cycle(s,feeds,{},900001)
    buy(s['main'],15,150,'ALGOEUR','trend',900001)
    drop=dict(feeds);drop['ALGOEUR']=(rows,140.,140.1,1000000.)
    cycle(s,drop,{},900061)
    assert s['main']['qty']==0 and s['cooldowns']['ALGOEUR']==900061+21600
    assert s['loss_streak']['ALGOEUR']==1
    with tempfile.TemporaryDirectory() as d:
        root=Path(d);(root/'history').mkdir()
        (root/'history'/'XBTEUR_60.csv').write_text('0,100,101,99,100,10,5\n3600,100,101,99,100,10,5\n')
        assert len(import_history('XBTEUR',root,3600))==1
    assert archive_pair('folder/XXBTZEUR_60.csv')=='XBTEUR'
    assert archive_pair('folder/SOLEUR_5.csv') is None
    disjoint=rows[:125]+[[r[0]+3600*10,*r[1:]] for r in rows[125:]]
    assert list(segments(disjoint))==[(0,125),(125,250)]
    assert research(disjoint)['segments']==2 and not research(disjoint)['admissibles']
    from unittest.mock import patch
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:z.writestr('XBTEUR_60.csv','0,100,101,99,100,10,5\n')
    payload=buf.getvalue()
    class Response(io.BytesIO):
        def __init__(self,a,b,status=206):
            super().__init__(payload[a:b+1]);self.status=status;self.headers={'Content-Range':f'bytes {a}-{b}/{len(payload)}'}
    def fake(req,timeout):
        a,b=map(int,req.get_header('Range').split('=')[1].split('-'));return Response(a,b)
    with patch('urllib.request.urlopen',fake):
        with RangeZip('https://example.invalid/archive.zip') as remote,zipfile.ZipFile(remote) as z:assert z.read('XBTEUR_60.csv').startswith(b'0,100')
    with patch('urllib.request.urlopen',lambda *a,**k:Response(0,0,200)):
        try:RangeZip('https://example.invalid/archive.zip')
        except OSError:pass
        else:raise AssertionError('Full download should be refused')
    # Experimental entry with synthetic momentum, even when strict gate is empty.
    rising=[[i*3600,100+i*.6,101+i*.6,99+i*.6,100+i*.6,10.] for i in range(250)]
    assert experimental_signal(rising) is not None
    s=fresh();testfeeds={k:(rising,249.3,249.4,1000000.) for k in PAIRS}
    cycle(s,testfeeds,{},900001)
    e=s['experimental'];assert e['p']['qty']>0 and s['main']['cash']==100
    pair=e['p']['pair'];assert e['p']['cash']==80
    cycle(s,testfeeds,{},900061);assert len(e['p']['trades'])==1
    dropped=dict(testfeeds);dropped[pair]=(rising,235.,235.1,1000000.)
    cycle(s,dropped,{},900121);assert e['p']['qty']==0 and e['p']['closed']==1 and e['cooldowns'][pair]==921721
    cycle(s,dropped,{},900181);assert len(e['p']['trades'])==2
    assert experimental_snapshot(s)['mean_net']<0
    s=fresh();cycle(s,{'XBTEUR':testfeeds['XBTEUR']},{},900001);assert s['experimental']['p']['cash']==100
    print('Tests synthétiques réussis : frais, backtest chronologique, stress spread, absence de fuite future dans les indicateurs, doublons, flux incomplet, sauvegarde et rollback.')

def main():
    if '--self-test' in sys.argv:self_test();return
    ROOT.mkdir(parents=True,exist_ok=True);s=json.loads(FILE.read_text()) if FILE.exists() else fresh()
    if not FILE.exists() and (ROOT/'alpha_v64.json').exists():
        s=json.loads((ROOT/'alpha_v64.json').read_text())
        if s.get('version')!=64:raise ValueError('Sauvegarde V6.4 invalide')
        s['version']=65
    elif not FILE.exists() and (ROOT/'alpha_v63.json').exists():
        old=json.loads((ROOT/'alpha_v63.json').read_text())
        if old.get('version')!=63:raise ValueError('Sauvegarde V6.3 invalide')
        s=old;s['version']=65
        for q in s['pairs'].values():q.pop('history_revision',None);q['test']=None
    if s.get('version')!=65:raise ValueError('Version de sauvegarde inattendue')
    s.setdefault('experimental',experimental_state())
    save(s)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if PASSWORD:
                wanted='Basic '+base64.b64encode(('alpha:'+PASSWORD).encode()).decode()
                if not hmac.compare_digest(self.headers.get('Authorization',''),wanted):
                    self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Alpha"');self.end_headers();return
            if self.path=='/data':body=json.dumps(snapshot(s),allow_nan=False).encode();typ='application/json'
            elif self.path=='/':body=PAGE.encode();typ='text/html; charset=utf-8'
            else:self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type',typ);self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
        def log_message(self,*args):pass
    threading.Thread(target=archive_worker,daemon=True).start()
    threading.Thread(target=engine,args=(s,),daemon=True).start();ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8080'))),Handler).serve_forever()

if __name__=='__main__':main()
