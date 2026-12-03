import os
import json
import time
import math
import sys
import threading
import urllib.request
import tempfile

from pathlib import Path
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAIRS = ('XBTEUR', 'ETHEUR', 'SOLEUR')
METHODS = ('cash', 'hold', 'trend', 'multihorizon')

FEE = 0.004
SLIP = 0.001
INITIAL = 100.0

ROOT = Path(os.environ.get(
    'RAILWAY_VOLUME_MOUNT_PATH', '/data'
))

FILE = ROOT / 'alpha_v3.json'
LOCK = threading.RLock()


def utc(t=None):
    return datetime.fromtimestamp(
        time.time() if t is None else t,
        timezone.utc
    ).isoformat()


def load_market(pair):
    url = (
        'https://api.kraken.com/0/public/OHLC'
        f'?pair={pair}&interval=60'
    )

    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'AlphaTraderPaper/3.0'}
    )

    with urllib.request.urlopen(req, timeout=20) as f:
        d = json.load(f)

    if d['error']:
        raise ValueError(str(d['error']))

    values = [
        v for k, v in d['result'].items()
        if k != 'last'
    ]

    if len(values) != 1:
        raise ValueError('Unexpected OHLC response')

    rows = [
        (int(r[0]), float(r[4]))
        for r in values[0][:-1]
    ]

    if len(rows) < 150 or any(
        not math.isfinite(p) or p <= 0
        for _, p in rows
    ):
        raise ValueError('Insufficient or invalid candles')

    if any(
        b[0] - a[0] != 3600
        for a, b in zip(rows, rows[1:])
    ):
        raise ValueError('Missing or unordered candles')

    if not 0 <= time.time() - (
        rows[-1][0] + 3600
    ) < 7200:
        raise ValueError('Stale market data')

    return rows


def signal(prices, i, name):

    if name == 'cash':
        return False

    if name == 'hold':
        return True

    if i < 95:
        return False

    if name == 'trend':
        return (
            sum(prices[i-11:i+1]) / 12
            >
            sum(prices[i-47:i+1]) / 48
        )

    if name == 'multihorizon':
        a = sum(prices[i-23:i+1]) / 24
        return (
            prices[i] > a >
            sum(prices[i-95:i+1]) / 96
        )

    raise ValueError(name)


def portfolio():
    return dict(
        cash=INITIAL,
        qty=0.,
        cost=0.,
        fees=0.,
        peak=INITIAL,
        dd=0.,
        closed=0,
        wins=0,
        realized=0.,
        history=[]
    )


def value(p, price):
    return (
        p['cash']
        + p['qty'] * price
        * (1-SLIP) * (1-FEE)
    )


def step(p, want, price, t):

    if want and p['qty'] == 0 and p['cash'] > 0:

        amount = p['cash']
        fee = amount * FEE

        p['qty'] = (
            (amount-fee) / (price*(1+SLIP))
        )

        p['cash'] = 0.
        p['cost'] = amount
        p['fees'] += fee

        p['history'].append([
            utc(t),
            'ACHAT',
            round(amount, 4)
        ])

    elif not want and p['qty'] > 0:

        gross = p['qty'] * price * (1-SLIP)
        fee = gross * FEE

        p['cash'] = gross-fee
        p['qty'] = 0.
        p['fees'] += fee

        profit = p['cash'] - p['cost']

        p['realized'] += profit
        p['closed'] += 1
        p['wins'] += int(profit > 0)

        p['history'].append([
            utc(t),
            'VENTE',
            round(profit, 4)
        ])

    v = value(p, price)

    p['peak'] = max(p['peak'], v)

    p['dd'] = max(
        p['dd'],
        1-v/p['peak']
    )

    p['history'] = p['history'][-1000:]


def metrics(p, price):

    v = value(p, price)

    return dict(
        capital=round(v, 4),
        rendement=round(100*(v/INITIAL-1), 4),
        drawdown=round(p['dd']*100, 4),
        ventes=p['closed'],
        reussite=(
            round(100*p['wins']/p['closed'], 2)
            if p['closed'] else None
        ),
        frais=round(p['fees'], 4),
        realise=round(p['realized'], 4),
        position=bool(p['qty']),
        transactions=p['history'][-8:]
    )


def test(rows, start, end, name):

    p = portfolio()
    prices = [r[1] for r in rows]

    for i in range(start, end):
        step(
            p,
            signal(prices, i-1, name)
            and i < end-1,
            prices[i],
            rows[i][0]+3600
        )

    return metrics(p, prices[end-1])


def backtest(rows):

    split = max(97, int(len(rows)*.7))

    return dict(
        bougies=len(rows),
        debut=utc(rows[97][0]),
        separation=utc(rows[split][0]),
        fin=utc(rows[-1][0]+3600),

        developpement={
            n: test(rows, 97, split, n)
            for n in METHODS
        },

        hors_echantillon={
            n: test(rows, split, len(rows), n)
            for n in METHODS
        }
    )


def fresh():

    return dict(
        version=3,
        started=utc(),
        pairs={},
        errors={},
        updated=None
    )


def atomic_save(state, path=FILE):

    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    tmp = path.with_suffix('.tmp')

    with tmp.open('w', encoding='utf-8') as f:

        json.dump(state, f, allow_nan=False)

        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp, path)


def update_pair(state, pair, rows):

    prices = [r[1] for r in rows]

    t, price = rows[-1]

    if pair not in state['pairs']:

        state['pairs'][pair] = dict(
            last=t,
            price=price,
            backtest=backtest(rows),
            portfolios={
                n: portfolio()
                for n in METHODS
            },
            gaps=0,
            curve=[]
        )

    else:

        q = state['pairs'][pair]

        if t < q['last']:
            raise ValueError(
                'Market timestamp reversed'
            )

        if t > q['last']:

            if t-q['last'] > 3600:

                q['gaps'] += (
                    int((t-q['last'])/3600)-1
                )

            for n, p in q['portfolios'].items():

                step(
                    p,
                    signal(
                        prices,
                        len(prices)-2,
                        n
                    ),
                    price,
                    t+3600
                )

            q['last'] = t
            q['price'] = price

    q = state['pairs'][pair]

    if not q['curve'] or q['curve'][-1]['t'] != t:

        q['curve'].append(dict(
            t=t,
            **{
                n: round(value(p, price), 4)
                for n, p in q['portfolios'].items()
            }
        ))

        q['curve'] = q['curve'][-2000:]


def engine(state):

    while True:

        for pair in PAIRS:

            try:

                rows = load_market(pair)

                with LOCK:

                    update_pair(
                        state, pair, rows
                    )

                    state['errors'].pop(
                        pair, None
                    )

                    state['updated'] = utc()

                    atomic_save(state)

            except Exception as e:

                with LOCK:

                    state['errors'][pair] = str(e)

                print(
                    pair,
                    repr(e),
                    flush=True
                )

            time.sleep(2)

        time.sleep(300)


def snapshot(state):

    with LOCK:

        pairs = {

            k: dict(

                last=utc(q['last']+3600),
                price=q['price'],
                gaps=q['gaps'],

                live={
                    n: metrics(p, q['price'])
                    for n, p in q['portfolios'].items()
                },

                historique=q['backtest'],

                curve=q['curve'][-720:]

            )

            for k, q in state['pairs'].items()

        }

        old = None

        try:

            with (
                ROOT/'alpha_v2.json'
            ).open(encoding='utf-8') as f:

                v2 = json.load(f)

            old = dict(
                realise=v2['realized'],
                cash=v2['cash'],
                positions=len(v2['positions'])
            )

        except (
            OSError,
            ValueError,
            KeyError,
            TypeError
        ):
            pass

        return dict(
            mode='SIMULATION',
            started=state['started'],
            updated=state['updated'],
            errors=dict(state['errors']),
            v2=old,
            pairs=pairs
        )


PAGE = r'''
<!doctype html>
<html lang="fr">

<meta charset="utf-8">

<meta name="viewport"
content="width=device-width,initial-scale=1">

<title>Alpha Trader V3</title>

<style>

body {
    font:16px system-ui;
    background:#10141e;
    color:#eef2ff;
    margin:auto;
    padding:16px;
    max-width:950px
}

h1 {
    color:#8eafff
}

section {
    background:#202938;
    border-radius:14px;
    padding:15px;
    margin:12px 0;
    overflow:auto
}

table {
    border-collapse:collapse;
    width:100%;
    font-size:14px
}

td,th {
    padding:9px 5px;
    text-align:right;
    border-bottom:1px solid #394557;
    white-space:nowrap
}

td:first-child,th:first-child {
    text-align:left
}

.pos {
    color:#72dbab
}

.neg {
    color:#ff9292
}

small {
    color:#bac6db
}

select {
    font:inherit;
    padding:8px
}

svg {
    width:100%;
    height:auto
}

button {
    padding:8px
}

</style>

<h1>ALPHA TRADER V3</h1>

<p>
Simulation uniquement.
100 EUR virtuels par strategie et par actif.
Portefeuilles independants.
</p>

<section id="status">
Chargement...
</section>

<section id="old"></section>

<label>
Actif :

<select id="pair">
<option>XBTEUR</option>
<option>ETHEUR</option>
<option>SOLEUR</option>
</select>

</label>

<div id="content"></div>

<p><small>

Frais estimes 0,4 % par ordre.
Glissement 0,1 %.

Execution simulee au cours de cloture
horaire suivant le signal.

Aucune selection automatique de strategie.
Aucun ordre reel.

</small></p>

<script>

const el = x => document.getElementById(x);

const names = {
    cash:'Euros',
    hold:'Achat-conservation',
    trend:'Tendance',
    multihorizon:'Multihorizon'
};

let last = null;

const fmt = v => Number(v).toFixed(2);

const pct = v =>
`<span class="${v<0?'neg':'pos'}">
${v>0?'+':''}${fmt(v)} %
</span>`;

function table(data) {

    return '<table><tr>'+
    '<th>Strategie</th>'+
    '<th>Rendement</th>'+
    '<th>Baisse max.</th>'+
    '<th>Ventes</th>'+
    '<th>Frais EUR</th></tr>'+

    Object.entries(data).map(([k,v])=>`

    <tr>
    <td>${names[k]}</td>
    <td>${pct(v.rendement)}</td>
    <td>${fmt(v.drawdown)} %</td>
    <td>${v.ventes}</td>
    <td>${fmt(v.frais)}</td>
    </tr>

    `).join('')+'</table>';

}

function render() {

    if(!last) return;

    const d = last;

    el('status').textContent =
    'Derniere collecte : '+
    (d.updated || 'en attente')+
    ' | '+

    (Object.keys(d.errors).length
    ? 'Erreurs : '+JSON.stringify(d.errors)
    : 'Aucune erreur signalee');

    el('old').textContent = d.v2
    ? 'V2 conservee sur disque. Resultat realise : '+
    fmt(d.v2.realise)+' EUR ; positions ouvertes : '+
    d.v2.positions

    : 'Fichier V2 non trouve ou illisible';

    let q = d.pairs[el('pair').value];

    if(!q) {
        el('content').textContent =
        'Donnees en attente';
        return;
    }

    let h = q.historique;

    el('content').innerHTML =

    '<section>'+
    '<h2>Simulation depuis le deploiement</h2>'+
    table(q.live)+
    '<p>Derniere bougie : '+q.last+
    ' | Bougies non simulees : '+q.gaps+
    '</p></section>'+

    '<section>'+
    '<h2>Backtest : developpement</h2>'+
    table(h.developpement)+
    '</section>'+

    '<section>'+
    '<h2>Backtest : hors echantillon</h2>'+
    table(h.hors_echantillon)+

    '<p><small>'+h.bougies+
    ' bougies horaires ; separation : '+
    h.separation+' ; fin : '+h.fin+

    '. Resultats exploratoires, non predictifs.'+
    '</small></p></section>'+

    '<section>'+
    '<h2>Dernieres transactions simulees</h2>'+

    Object.entries(q.live).map(([k,v])=>

    '<h3>'+names[k]+'</h3>'+

    '<p>Position : '+
    (v.position?'ouverte':'aucune')+

    ' | Realise : '+fmt(v.realise)+' EUR</p>'+

    '<pre style="white-space:pre-wrap">'+

    v.transactions.map(x=>
    x[0]+' '+x[1]+' '+fmt(x[2])+' EUR'
    ).join('\n')+

    '</pre>'

    ).join('')+'</section>';

}

async function refresh() {

    try {

        const r = await fetch(
            '/data',
            {cache:'no-store'}
        );

        if(!r.ok) throw Error();

        last = await r.json();

        render();

    } catch(e) {

        el('status').textContent =
        'Connexion interrompue ; donnees possiblement anciennes';

    }

}

el('pair').onchange = render;

refresh();

setInterval(refresh,15000);

</script>

</html>
'''


def self_test():

    p = portfolio()

    step(p, True, 100, 0)

    assert abs(
        value(p, 100)-99.00339500499501
    ) < 1e-8

    step(p, False, 100, 3600)

    assert p['closed'] == 1
    assert p['wins'] == 0

    assert abs(
        p['realized']-(p['cash']-100)
    ) < 1e-8

    rows = [
        (i*3600, 100+i*.2)
        for i in range(250)
    ]

    r = backtest(rows)

    assert (
        r['hors_echantillon']['cash']
        ['rendement'] == 0
    )

    assert (
        r['hors_echantillon']['hold']
        ['rendement'] > 0
    )

    s = fresh()

    update_pair(s, 'XBTEUR', rows)

    assert not (
        s['pairs']['XBTEUR']
        ['portfolios']['hold']['qty']
    )

    rows.append((250*3600, 150.))

    update_pair(s, 'XBTEUR', rows)

    q = s['pairs']['XBTEUR']

    assert q['portfolios']['hold']['qty'] > 0

    n = len(
        q['portfolios']['hold']['history']
    )

    update_pair(s, 'XBTEUR', rows)

    assert len(
        q['portfolios']['hold']['history']
    ) == n

    with tempfile.TemporaryDirectory() as d:

        path = Path(d)/'state.json'

        atomic_save(s, path)

        assert json.loads(
            path.read_text()
        ) == s

    print('Self-tests passed')


def main():

    if '--self-test' in sys.argv:

        self_test()
        return

    ROOT.mkdir(
        parents=True,
        exist_ok=True
    )

    state = (
        json.loads(
            FILE.read_text(encoding='utf-8')
        )
        if FILE.exists()
        else fresh()
    )

    if state.get('version') != 3:

        raise ValueError(
            'Unexpected state version'
        )

    atomic_save(state)

    class Handler(BaseHTTPRequestHandler):

        def do_GET(self):

            if self.path == '/data':

                body = json.dumps(
                    snapshot(state),
                    allow_nan=False
                ).encode()

                typ = 'application/json'

            elif self.path == '/':

                body = PAGE.encode()

                typ = 'text/html; charset=utf-8'

            else:

                self.send_error(404)
                return

            self.send_response(200)

            self.send_header(
                'Content-Type',
                typ
            )

            self.send_header(
                'Cache-Control',
                'no-store'
            )

            self.end_headers()

            self.wfile.write(body)

        def log_message(self, *args):
            pass

    threading.Thread(
        target=engine,
        args=(state,),
        daemon=True
    ).start()

    ThreadingHTTPServer(
        (
            '0.0.0.0',
            int(os.getenv('PORT','8080'))
        ),
        Handler
    ).serve_forever()


if __name__ == '__main__':
    main()
