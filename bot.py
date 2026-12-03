"""Alpha Trader V6.1 - Simulation uniquement."""
import os, json, time, math, threading, urllib.request, tempfile, sys, base64, hmac, copy
from pathlib import Path
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAIRS=('XBTEUR','ETHEUR','SOLEUR')
METHODS=('cash','hold','trend','breakout','pullback')
INITIAL=100.
FEE=.008
SLIP=.001
MAX_SPREAD=.005

ROOT=Path(os.environ.get('RAILWAY_VOLUME_MOUNT_PATH','/data'))
FILE=ROOT/'alpha_v61.json'
LOCK=threading.RLock()
PASSWORD=os.getenv('DASHBOARD_PASSWORD','')

def utc(t=None):
    return datetime.fromtimestamp(
        time.time() if t is None else t,
        timezone.utc
    ).isoformat()

def api(endpoint,pair,extra=''):
    url=f'https://api.kraken.com/0/public/{endpoint}?pair={pair}{extra}'
    req=urllib.request.Request(
        url,headers={'User-Agent':'AlphaPaper/6.1'}
    )
    with urllib.request.urlopen(req,timeout=15) as f:
        d=json.load(f)
    if d['error']:
        raise ValueError(str(d['error']))
    values=[v for k,v in d['result'].items() if k!='last']
    if len(values)!=1:
        raise ValueError('Reponse inattendue')
    return values[0]

def fetch(pair):
    raw=api('OHLC',pair,'&interval=60')[:-1]
    rows=[
        [int(r[0]),*[float(r[i]) for i in (1,2,3,4,6)]]
        for r in raw
    ]
    if len(rows)<200 or any(
        not all(math.isfinite(x) for x in r)
        or min(r[1:5])<=0
        or r[5]<0
        or r[2]<max(r[1],r[4])
        or r[3]>min(r[1],r[4])
        for r in rows
    ):
        raise ValueError('Bougies invalides')
    if any(
        b[0]-a[0]!=3600
        for a,b in zip(rows,rows[1:])
    ):
        raise ValueError('Bougies manquantes')
    if rows[-1][0]!=(int(time.time())//3600-1)*3600:
        raise ValueError('Bougie ancienne')
    q=api('Ticker',pair)
    bid=float(q['b'][0])
    ask=float(q['a'][0])
    if not (
        math.isfinite(bid)
        and math.isfinite(ask)
        and 0<bid<=ask
    ):
        raise ValueError('Cotation invalide')
    return rows,bid,ask

def features(rows,i):
    if i<96:
        return None
    r=rows[i]
    close=r[4]
    prev=rows[i-1][4]
    avg=lambda n:sum(
        x[4] for x in rows[i-n+1:i+1]
    )/n
    vol=sum(
        max(
            x[2]-x[3],
            abs(x[2]-rows[j-1][4]),
            abs(x[3]-rows[j-1][4])
        )
        for j,x in enumerate(rows[i-13:i+1],i-13)
    )/14/close
    baseline=sum(x[5] for x in rows[i-24:i])/24
    return dict(
        close=close,
        prev=prev,
        fast=avg(12),
        mid=avg(24),
        slow=avg(96),
        atr=vol,
        vr=r[5]/baseline if baseline>0 else 0.,
        high=max(x[2] for x in rows[i-24:i]),
        momentum=close/rows[i-6][4]-1
    )

def wants(f,name,holding=False):
    if name=='cash':
        return False
    if name=='hold':
        return True
    if not f:
        return False
    c=f['close']
    mid=f['mid']
    slow=f['slow']
    fast=f['fast']
    if holding:
        return c>slow and fast>mid*.99
    if not (c>mid>slow and f['atr']<.045):
        return False
    if name=='trend':
        return fast>mid and f['momentum']>.004
    if name=='breakout':
        return c>f['high'] and f['vr']>1.3
    if name=='pullback':
        return (
            f['prev']<mid*1.005
            and c>f['prev']
            and c<mid*1.02
            and f['vr']>.8
        )
    return False

def portfolio():
    return dict(
        cash=INITIAL,
        qty=0.,
        cost=0.,
        entry=0.,
        pair=None,
        method=None,
        fees=0.,
        realized=0.,
        closed=0,
        wins=0,
        peak=INITIAL,
        dd=0.,
        trades=[]
    )

def net(p,bid):
    return p['qty']*bid*(1-SLIP)*(1-FEE)

def value(p,bid):
    return p['cash']+net(p,bid)

def mark(p,bid):
    v=value(p,bid)
    p['peak']=max(p['peak'],v)
    p['dd']=max(p['dd'],1-v/p['peak'])
    return v

def buy(p,amount,ask,pair,method,t):
    if not all(
        math.isfinite(x) for x in (amount,ask)
    ) or ask<=0:
        raise ValueError('Prix ou montant invalide')
    if (
        p['qty']
        or amount<10
        or amount>p['cash']+1e-8
    ):
        return
    fee=amount*FEE
    p['qty']=(amount-fee)/(ask*(1+SLIP))
    p['entry']=ask*(1+SLIP)
    p['cash']-=amount
    p['cost']=amount
    p['pair']=pair
    p['method']=method
    p['fees']+=fee
    p['trades'].append(dict(
        date=utc(t),
        action='ACHAT',
        actif=pair,
        strat=method,
        montant=round(amount,4),
        prix=round(p['entry'],8)
    ))

def sell(p,bid,t,reason):
    if not p['qty']:
        return
    if not math.isfinite(bid) or bid<=0:
        raise ValueError('Prix de vente invalide')
    gross=p['qty']*bid*(1-SLIP)
    fee=gross*FEE
    profit=gross-fee-p['cost']
    p['cash']+=gross-fee
    p['realized']+=profit
    p['fees']+=fee
    p['closed']+=1
    p['wins']+=int(profit>0)
    p['trades'].append(dict(
        date=utc(t),
        action='VENTE',
        actif=p['pair'],
        strat=p['method'],
        resultat=round(profit,4),
        raison=reason
    ))
    p.update(
        qty=0.,
        cost=0.,
        entry=0.,
        pair=None,
        method=None
    )

def metrics(p,bid):
    v=value(p,bid)
    return dict(
        capital=round(v,4),
        cash=round(p['cash'],4),
        rendement=round(v-INITIAL,4),
        latent=round(v-INITIAL-p['realized'],4),
        realise=round(p['realized'],4),
        frais=round(p['fees'],4),
        drawdown=round(p['dd']*100,3),
        ventes=p['closed'],
        gagnantes=p['wins'],
        position=p['pair'],
        strategie=p['method'],
        transactions=p['trades'][-30:]
    )

def historical(rows,fs,start,end,method,spread=.001):
    p=portfolio()
    for i in range(start,end):
        price=rows[i][1]
        t=rows[i][0]
        bid=price*(1-spread/2)
        ask=price*(1+spread/2)
        want=wants(fs[i-1],method,bool(p['qty']))
        if p['qty'] and (
            not want
            or (
                method!='hold'
                and bid<p['entry']*.96
            )
        ):
            sell(p,bid,t,'Signal/stop horaire')
        elif not p['qty'] and want and i<end-1:
            buy(
                p,
                p['cash'] if method=='hold' else p['cash']*.35,
                ask,'TEST',method,t
            )
        mark(p,rows[i][4]*(1-spread/2))
    sell(
        p,
        rows[end-1][4]*(1-spread/2),
        rows[end-1][0]+3600,
        'Fin du test'
    )
    mark(p,0.)
    return metrics(p,0.)

def research(rows):
    fs=[features(rows,i) for i in range(len(rows))]
    start=97
    n=len(rows)-start
    cuts=[
        start,
        start+n//3,
        start+2*n//3,
        len(rows)
    ]
    windows=[
        {
            m:historical(rows,fs,a,b,m)
            for m in METHODS
        }
        for a,b in zip(cuts,cuts[1:])
    ]
    stress=[
        {
            m:historical(rows,fs,a,b,m,spread=.005)
            for m in METHODS
        }
        for a,b in zip(cuts,cuts[1:])
    ]
    eligible=[]
    for m in METHODS[2:]:
        if all(
            w[m]['ventes']>=3
            and w[m]['rendement']>
            max(0,w['hold']['rendement'])
            and w[m]['drawdown']<=10
            for w in windows
        ) and all(
            w[m]['rendement']>0
            for w in stress
        ):
            eligible.append(m)
    eligible.sort(
        key=lambda m:min(
            w[m]['rendement'] for w in stress
        ),
        reverse=True
    )
    return dict(
        bougies=len(rows),
        debut=utc(rows[start][0]),
        separation=utc(rows[cuts[1]][0]),
        fin=utc(rows[-1][0]+3600),
        fenetres=windows,
        stress=stress,
        admissibles=eligible
    )

def fresh():
    return dict(
        version=61,
        started=utc(),
        main=portfolio(),
        pairs={},
        errors={},
        updated=None,
        paused=False,
        last=None,
        curve=[],
        decision='En attente des donnees'
    )

def save(s,path=FILE):
    path.parent.mkdir(
        parents=True,exist_ok=True
    )
    tmp=path.with_suffix('.tmp')
    with tmp.open('w',encoding='utf-8') as f:
        json.dump(s,f,allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp,path)

def cycle(s,feeds,errors,stamp):
    s['errors']=dict(errors)
    s['updated']=utc(stamp)
    s['decision']='Aucun signal admissible'

    for pair,(rows,bid,ask) in feeds.items():
        q=s['pairs'].setdefault(
            pair,
            dict(
                last=None,
                rows=[],
                test=None,
                shadow={n:portfolio() for n in METHODS},
                gaps=0
            )
        )
        q.update(
            bid=bid,
            ask=ask,
            quote=stamp,
            feature=features(rows,len(rows)-1)
        )
        t=rows[-1][0]
        new=q['last']!=t

        if new:
            if q['last'] is not None and t<q['last']:
                raise ValueError('Horodatage inverse')
            if q['last'] is not None:
                q['gaps']+=max(
                    0,(t-q['last'])//3600-1
                )
            merged={r[0]:r for r in q['rows']}
            merged.update({r[0]:r for r in rows})
            archive=sorted(merged.values())[-2160:]
            k=len(archive)-1
            while (
                k>0
                and archive[k][0]-archive[k-1][0]==3600
            ):
                k-=1
            q['rows']=archive[k:]
            q['test']=research(q['rows'])
            q['last']=t

        spread=(ask-bid)/((ask+bid)/2)

        for n,p in q['shadow'].items():
            if p['qty'] and (
                (
                    new
                    and not wants(q['feature'],n,True)
                )
                or (
                    n!='hold'
                    and bid<p['entry']*.96
                )
            ):
                sell(p,bid,stamp,'Signal/stop')
            elif (
                new
                and not p['qty']
                and spread<=MAX_SPREAD
                and wants(q['feature'],n)
            ):
                buy(
                    p,
                    p['cash'] if n=='hold' else p['cash']*.35,
                    ask,pair,n,stamp
                )
            mark(p,bid)

    p=s['main']
    pair=p['pair']
    q=s['pairs'].get(pair,{})
    bid=q.get('bid',0.)
    sold=False

    if p['qty'] and pair in feeds:
        if (
            not wants(q['feature'],p['method'],True)
            or bid<p['entry']*.96
        ):
            sell(p,bid,stamp,'Signal/stop')
            sold=True

    v=mark(p,bid)

    if v<=p['peak']*.90:
        s['paused']=True

    if s['paused'] and p['qty'] and pair in feeds:
        sell(p,bid,stamp,'Limite de baisse')
        sold=True

    complete=len(feeds)==len(PAIRS) and not errors

    synchronized=complete and len({
        r[-1][0] for r,b,a in feeds.values()
    })==1

    if not synchronized:
        s['decision']='Données incomplètes ou désynchronisées'

    if s['paused']:
        s['decision']='Limite de baisse atteinte'

    if synchronized:
        t=next(iter(feeds.values()))[0][-1][0]

        if s['last']!=t:
            s['last']=t

            if (
                not p['qty']
                and not s['paused']
                and not sold
            ):
                candidates=[]

                for pair in PAIRS:
                    q=s['pairs'][pair]
                    f=q['feature']
                    spread=(
                        q['ask']-q['bid']
                    )/((q['ask']+q['bid'])/2)

                    if spread>MAX_SPREAD:
                        continue

                    for n in q['test']['admissibles']:
                        if wants(f,n):
                            candidates.append((
                                min(
                                    w[n]['rendement']
                                    for w in q['test']['fenetres']
                                ),
                                pair,n
                            ))

                if candidates:
                    _,pair,n=max(candidates)
                    q=s['pairs'][pair]
                    buy(
                        p,p['cash']*.35,
                        q['ask'],pair,n,stamp
                    )
                    if p['qty']:
                        s['decision']='Entree simulee : '+pair+' / '+n

                elif not any(
                    q['test']['admissibles']
                    for q in s['pairs'].values()
                ):
                    s['decision']='Aucune strategie admissible apres les tests'

        elif not s['paused']:
            s['decision']='Attente de la prochaine bougie horaire'

    if p['qty'] and not s['paused']:
        s['decision']='Position simulee ouverte : '+p['pair']

    bid=s['pairs'].get(p['pair'],{}).get('bid',0.)
    v=mark(p,bid)

    s['curve'].append([stamp,round(v,4)])
    s['curve']=s['curve'][-10000:]

def snapshot(s):
    with LOCK:
        p=s['main']
        bid=s['pairs'].get(p['pair'],{}).get('bid',0.)
        old={}

        for v in (2,3,6):
            try:
                a=json.loads(
                    (ROOT/f'alpha_v{v}.json').read_text()
                )
                old[str(v)]={
                    'conserve':True,
                    'realise':a.get('realized')
                }
            except (OSError,ValueError):
                old[str(v)]={'conserve':False}

        return dict(
            main=metrics(p,bid),
            started=s['started'],
            updated=s['updated'],
            errors=s['errors'].copy(),
            paused=s['paused'],
            decision=s['decision'],
            curve=s['curve'][-500:],
            archives=old,
            pairs={
                k:dict(
                    test=q['test'],
                    gaps=q['gaps'],
                    quote=utc(q['quote']),
                    spread=round(
                        100*(q['ask']-q['bid'])/
                        ((q['ask']+q['bid'])/2),3
                    ),
                    shadow={
                        n:metrics(z,q['bid'])
                        for n,z in q['shadow'].items()
                    }
                )
                for k,q in s['pairs'].items()
            }
        )

def commit_cycle(s,feeds,errors,stamp,path=FILE):
    candidate=copy.deepcopy(s)
    cycle(candidate,feeds,errors,stamp)
    save(candidate,path)
    s.clear()
    s.update(candidate)

def engine(s):
    while True:
        feeds={}
        errors={}
        began=time.time()

        for pair in PAIRS:
            try:
                feeds[pair]=fetch(pair)
            except Exception as e:
                errors[pair]=str(e)
                print(pair,repr(e),flush=True)
            time.sleep(1)

        stamp=time.time()

        for pair in list(feeds):
            if (
                stamp-began>45
                or feeds[pair][0][-1][0]!=
                (int(stamp)//3600-1)*3600
            ):
                errors[pair]='Collecte trop lente ou bougie depassee'
                del feeds[pair]

        try:
            with LOCK:
                commit_cycle(
                    s,feeds,errors,stamp
                )
        except Exception as e:
            with LOCK:
                s['errors']['moteur']=str(e)
            print(repr(e),flush=True)

        time.sleep(60)

PAGE=r'''
<!doctype html>
<html lang="fr">
<meta charset="utf-8">
<meta name="viewport"
content="width=device-width,initial-scale=1">

<title>Alpha Trader V6.1</title>

<style>
body{
font:16px system-ui;
background:#10141e;
color:#eef2ff;
padding:16px;
max-width:780px;
margin:auto
}
h1{
color:#8eafff;
font-size:30px
}
section,details{
background:#202938;
border-radius:16px;
padding:16px;
margin:12px 0
}
small{color:#b4c0d5}
.big{
font-size:44px;
font-weight:700
}
.pos{color:#72dbab}
.neg{color:#ff9292}
.grid{
display:grid;
grid-template-columns:1fr 1fr;
gap:14px
}
b{
display:block;
font-size:21px
}
svg{
width:100%;
height:auto
}
table{
width:100%;
border-collapse:collapse;
font-size:13px
}
td,th{
padding:7px 3px;
text-align:right;
border-bottom:1px solid #475569
}
td:first-child,th:first-child{
text-align:left
}
summary{
cursor:pointer;
font-weight:600
}
pre{
white-space:pre-wrap;
overflow-wrap:anywhere
}
select{font:inherit}
</style>

<h1>ALPHA TRADER V6.1</h1>
<p>Simulation uniquement - aucun ordre reel</p>

<section>
<small>Capital principal - Depart 100 EUR</small>
<div class="big" id="capital">--</div>
<b id="result"></b>
<p id="status">Chargement...</p>
<p id="decision"></p>
<svg id="chart" viewBox="0 0 320 110"></svg>
<small id="range"></small>
</section>

<section class="grid" id="stats"></section>

<section>
<h3>Position ouverte</h3>
<div id="position"></div>
</section>

<section>
<h3>Dernieres transactions</h3>
<div id="trades"></div>
</section>

<details>
<summary>Analyses avancees et strategies</summary>
<p>Portefeuilles de recherche independants,
non cumules au solde principal.</p>
<select id="pair">
<option>XBTEUR</option>
<option>ETHEUR</option>
<option>SOLEUR</option>
</select>
<div id="research"></div>
</details>

<details>
<summary>Archives et limites</summary>
<p id="archives"></p>
<p>
Frais hypothetiques : 0,8 % par ordre.
Glissement : 0,1 %.
Tests historiques horaires.
Spread historique suppose : 0,1 %.
Stress : 0,5 %.
Trois fenetres exploratoires.
Aucune preuve de rentabilite.
Baisse maximale cible de 10 % non garantie.
</p>
</details>

<script>

const el=x=>document.getElementById(x);
const f=x=>Number(x).toFixed(2);
const sign=x=>(x>0?'+':'')+f(x);

const names={
cash:'Euros',
hold:'Conservation',
trend:'Tendance',
breakout:'Cassure',
pullback:'Repli'
};

let last;

const stat=(n,v)=>
`<div><small>${n}</small><b>${v}</b></div>`;

function table(d){

return '<table><tr>'+
'<th>Strategie</th>'+
'<th>Resultat</th>'+
'<th>Baisse max.</th>'+
'<th>Ventes</th></tr>'+

Object.entries(d).map(([k,v])=>`

<tr>
<td>${names[k]}</td>
<td class="${v.rendement<0?'neg':'pos'}">
${sign(v.rendement)} %
</td>
<td>${f(v.drawdown)} %</td>
<td>${v.ventes}</td>
</tr>

`).join('')+'</table>';

}

function render(){

const d=last;

if(!d)return;

const p=d.main;

el('capital').textContent=f(p.capital)+' EUR';

el('result').textContent=
sign(p.rendement)+' EUR ('+
sign(p.rendement)+' %)';

el('result').className=
p.rendement<0?'neg':'pos';

const stale=
!d.updated||
Date.now()-Date.parse(d.updated)>180000;

el('status').textContent=

(stale
?'Donnees anciennes ou en attente'
:Object.keys(d.errors).length
?'Donnees incompletes - achats suspendus'
:d.paused
?'Protection active - achats suspendus'
:'Simulation active')

+' - '+

(d.updated
?new Date(d.updated).toLocaleString('fr-FR')
:'');

el('decision').textContent=d.decision;

el('stats').innerHTML=

stat('Euros disponibles',f(p.cash)+' EUR')+

stat('Gains realises',sign(p.realise)+' EUR')+

stat('Gains latents',sign(p.latent)+' EUR')+

stat('Frais simules',f(p.frais)+' EUR')+

stat('Ventes gagnantes',p.gagnantes)+

stat(
'Ventes perdantes ou nulles',
p.ventes-p.gagnantes
)+

stat('Baisse maximale',f(p.drawdown)+' %')+

stat(
'Taux de reussite',
p.ventes
?f(100*p.gagnantes/p.ventes)+' %'
:'--'
);

el('position').textContent=

p.position
?p.position+' - '+names[p.strategie]
:'Aucune - capital en euros';

el('trades').textContent='';

for(const t of [...p.transactions].reverse()){

const row=document.createElement('p');

row.textContent=

new Date(t.date).toLocaleString('fr-FR')+
' - '+t.action+' '+t.actif+' - '+

(t.action==='ACHAT'
?f(t.montant)
:sign(t.resultat))

+' EUR';

el('trades').append(row);

}

if(!p.transactions.length){

el('trades').textContent=
'Aucune transaction';

}

const a=d.curve.map(x=>x[1]);

const lo=Math.min(100,...a);

const hi=Math.max(100,...a);

el('range').textContent=

a.length
?f(lo)+' EUR - '+f(hi)+' EUR'
:'';

el('chart').innerHTML=

a.length>1

?`<polyline
fill="none"
stroke="${p.rendement<0?'#ff9292':'#72dbab'}"
stroke-width="2"
points="${a.map((v,i)=>
`${5+310*i/(a.length-1)},${95-80*(v-lo)/Math.max(.01,hi-lo)}`
).join(' ')}"/>`

:'';

const q=d.pairs[el('pair').value];

el('research').innerHTML=

q&&q.test

?'<h3>Simulation parallele</h3>'+
table(q.shadow)+

'<h3>Historique : fenetre 1</h3>'+
table(q.test.fenetres[0])+

'<h3>Historique : fenetre 2</h3>'+
table(q.test.fenetres[1])+

'<h3>Historique : fenetre 3</h3>'+
table(q.test.fenetres[2])+

'<h3>Stress spread : fenetre 3</h3>'+
table(q.test.stress[2])+

'<p>Strategies admissibles : '+

(q.test.admissibles.map(
n=>names[n]
).join(', ')||'aucune')+

'</p><p>'+q.test.bougies+

' bougies - spread actuel '+

f(q.spread)+' % - bougies manquees : '+

q.gaps+'</p>'

:'Donnees en attente';

el('archives').textContent=

'V2 : '+

(d.archives['2'].conserve
?'conservee':'non trouvee')+

' - V3 : '+

(d.archives['3'].conserve
?'conservee':'non trouvee')+

' - V6 : '+

(d.archives['6'].conserve
?'conservee':'non trouvee')+

'. Les anciens resultats ne sont pas ajoutes au capital actuel.';

}

async function refresh(){

try{

const r=await fetch(
'/data',
{cache:'no-store'}
);

if(!r.ok)throw Error();

last=await r.json();

render();

}catch(e){

el('status').textContent=
'Connexion interrompue : chiffres potentiellement anciens';

}

}

el('pair').onchange=render;

refresh();

setInterval(refresh,15000);

</script>
</html>
'''

def self_test():

    p=portfolio()
    buy(p,35,100,'XBTEUR','trend',0)

    assert p['cash']==65

    v=value(p,100)

    sell(p,100,1,'test')

    assert abs(p['cash']-v)<1e-9
    assert p['realized']<0

    rows=[
        [
            i*3600,
            100+i*.2,
            101+i*.2,
            99+i*.2,
            100+i*.2,
            10.
        ]
        for i in range(250)
    ]

    r=research(rows)

    assert all(
        w['cash']['rendement']==0
        for w in r['fenetres']
    )

    assert all(
        w['hold']['rendement']>0
        for w in r['fenetres']
    )

    s=fresh()

    feeds={
        k:(rows,149.7,149.8)
        for k in PAIRS
    }

    cycle(s,feeds,{},900001)

    assert s['main']['cash']==100

    n=len(
        s['pairs']['XBTEUR']
        ['shadow']['hold']['trades']
    )

    cycle(s,feeds,{},900061)

    assert len(
        s['pairs']['XBTEUR']
        ['shadow']['hold']['trades']
    )==n

    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'state.json'
        save(s,path)
        assert json.loads(path.read_text())==s

    p=portfolio()

    buy(p,100,100,'XBTEUR','trend',0)
    sell(p,100,1,'test')

    assert abs(
        p['cash']-
        100*(1-FEE)**2*(1-SLIP)/(1+SLIP)
    )<1e-9

    assert len(r['fenetres'])==3
    assert len(r['stress'])==3

    fs=[
        features(rows,i)
        for i in range(len(rows))
    ]

    changed=copy.deepcopy(rows)
    changed[-1][4]*=10

    assert fs[:-1]==[
        features(changed,i)
        for i in range(len(rows)-1)
    ]

    s=fresh()

    cycle(
        s,
        {'XBTEUR':feeds['XBTEUR']},
        {'ETHEUR':'test'},
        900001
    )

    assert s['main']['cash']==100
    assert s['errors']
    assert 'incomplètes' in s['decision']

    with tempfile.TemporaryDirectory() as d:

        path=Path(d)/'state.json'

        before=copy.deepcopy(s)

        bad=Path(d)/'directory'
        bad.mkdir()

        try:
            commit_cycle(s,feeds,{},900061,bad)
        except OSError:
            pass
        else:
            raise AssertionError('Expected write failure')

        assert s==before

        commit_cycle(s,feeds,{},900061,path)

        assert json.loads(path.read_text())==s

    print('Tests synthetiques reussis')

def main():

    if '--self-test' in sys.argv:
        self_test()
        return

    ROOT.mkdir(
        parents=True,
        exist_ok=True
    )

    s=(
        json.loads(FILE.read_text())
        if FILE.exists()
        else fresh()
    )

    if s.get('version')!=61:
        raise ValueError(
            'Version de sauvegarde inattendue'
        )

    save(s)

    class Handler(BaseHTTPRequestHandler):

        def do_GET(self):

            if PASSWORD:

                wanted='Basic '+base64.b64encode(
                    ('alpha:'+PASSWORD).encode()
                ).decode()

                if not hmac.compare_digest(
                    self.headers.get('Authorization',''),
                    wanted
                ):

                    self.send_response(401)

                    self.send_header(
                        'WWW-Authenticate',
                        'Basic realm="Alpha"'
                    )

                    self.end_headers()

                    return

            if self.path=='/data':

                body=json.dumps(
                    snapshot(s),
                    allow_nan=False
                ).encode()

                typ='application/json'

            elif self.path=='/':

                body=PAGE.encode()

                typ='text/html; charset=utf-8'

            else:

                self.send_error(404)
                return

            self.send_response(200)

            self.send_header(
                'Content-Type',typ
            )

            self.send_header(
                'Cache-Control','no-store'
            )

            self.end_headers()

            self.wfile.write(body)

        def log_message(self,*args):
            pass

    threading.Thread(
        target=engine,
        args=(s,),
        daemon=True
    ).start()

    ThreadingHTTPServer(
        (
            '0.0.0.0',
            int(os.getenv('PORT','8080'))
        ),
        Handler
    ).serve_forever()

if __name__=='__main__':
    main()
