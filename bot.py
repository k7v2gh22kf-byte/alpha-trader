import os
import json
import time
import threading
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAIRS = [
    "XBTEUR", "ETHEUR", "SOLEUR", "XRPEUR",
    "ADAEUR", "AVAXEUR", "LINKEUR", "DOTEUR"
]

INITIAL = 100.0
TARGET = 1000.0
FEE = 0.004
SLIPPAGE = 0.001
INTERVAL = 60
MAX_POSITIONS = 3
FILE = "/data/alpha_v2.json"

lock = threading.RLock()

def now():
    return datetime.now(timezone.utc).isoformat()

def initial_state():
    return {
        "cash": INITIAL,
        "positions": {},
        "prices": {},
        "trades": [],
        "curve": [],
        "realized": 0.0,
        "peak": INITIAL,
        "started": now(),
        "paused": False,
        "last_entry": {},
        "status": "Initialisation"
    }

os.makedirs("/data", exist_ok=True)

if os.path.exists(FILE):
    with open(FILE, encoding="utf-8") as f:
        state = json.load(f)
else:
    state = initial_state()

def save():
    with lock:
        tmp = FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, FILE)

def market(pair):
    url = (
        "https://api.kraken.com/0/public/OHLC"
        f"?pair={pair}&interval=15"
    )
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.load(r)

    if data["error"]:
        raise RuntimeError(str(data["error"]))

    result = data["result"]
    key = next(k for k in result if k != "last")
    rows = result[key]

    return rows[:-1], float(rows[-1][4])

def ema(values, period):
    value = sum(values[:period]) / period
    k = 2 / (period + 1)
    for x in values[period:]:
        value = x * k + value * (1 - k)
    return value

def atr(rows, period=14):
    ranges = []
    for i in range(1, len(rows)):
        high = float(rows[i][2])
        low = float(rows[i][3])
        prev = float(rows[i-1][4])
        ranges.append(max(
            high-low, abs(high-prev), abs(low-prev)
        ))
    return sum(ranges[-period:]) / period

def analyze(rows):
    if len(rows) < 60:
        return None

    closes = [float(r[4]) for r in rows]
    volumes = [float(r[6]) for r in rows]
    fast = ema(closes, 12)
    slow = ema(closes, 48)
    price = closes[-1]
    volatility = atr(rows) / price

    avg_volume = sum(volumes[-21:-1]) / 20
    volume_ratio = volumes[-1] / max(avg_volume, 1e-12)

    momentum = price / closes[-5] - 1
    resistance = max(float(r[2]) for r in rows[-21:-1])

    strategy = None

    if fast > slow and price > resistance and volume_ratio > 1.4:
        strategy = "Breakout"
    elif fast > slow and price > fast and momentum > 0.008:
        if volume_ratio > 1.1:
            strategy = "Momentum"

    score = momentum + (fast / slow - 1)

    if volatility > 0.04:
        strategy = None

    return {
        "strategy": strategy,
        "score": score,
        "fast": fast,
        "slow": slow,
        "volatility": volatility,
        "candle": int(rows[-1][0])
    }

def liquidation(pair, p):
    price = state["prices"].get(pair, p["entry"])
    return p["qty"] * price * (1-SLIPPAGE) * (1-FEE)

def equity():
    return state["cash"] + sum(
        liquidation(pair, p)
        for pair, p in state["positions"].items()
    )

def sell(pair, reason):
    p = state["positions"][pair]
    proceeds = liquidation(pair, p)
    profit = proceeds - p["cost"]

    state["cash"] += proceeds
    state["realized"] += profit

    state["trades"].append({
        "date": now(),
        "pair": pair,
        "action": "VENTE",
        "profit": round(profit, 4),
        "raison": reason
    })

    del state["positions"][pair]
    save()

def buy(pair, signal):
    capital = equity()
    stop = max(0.018, signal["volatility"] * 2.5)

    amount = min(
        state["cash"] - capital * 0.20,
        capital * 0.35,
        capital * 0.01 / (stop + 0.01)
    )

    if amount < 10:
        return

    price = state["prices"][pair]
    entry = price * (1 + SLIPPAGE)
    qty = amount * (1-FEE) / entry

    state["cash"] -= amount
    state["positions"][pair] = {
        "qty": qty,
        "entry": entry,
        "cost": amount,
        "peak": price,
        "stop": stop,
        "strategy": signal["strategy"]
    }

    state["last_entry"][pair] = signal["candle"]

    state["trades"].append({
        "date": now(),
        "pair": pair,
        "action": "ACHAT",
        "montant": round(amount, 2),
        "prix": entry,
        "strategie": signal["strategy"]
    })
    save()

def scan():
    signals = {}
    errors = []

    for pair in PAIRS:
        try:
            rows, price = market(pair)
            signal = analyze(rows)

            if signal is not None:
                with lock:
                    state["prices"][pair] = price
                signals[pair] = signal

        except Exception as e:
            errors.append(pair + ": " + str(e))

        time.sleep(1)

    with lock:
        for pair in list(state["positions"]):
            if pair not in signals:
                continue

            p = state["positions"][pair]
            price = state["prices"][pair]
            s = signals[pair]
            p["peak"] = max(p["peak"], price)

            gain = liquidation(pair, p) / p["cost"] - 1

            if price <= p["entry"] * (1-p["stop"]):
                sell(pair, "Stop loss")
            elif gain >= 0.05:
                sell(pair, "Prise de benefice")
            elif price <= p["peak"] * (1-p["stop"]):
                sell(pair, "Stop dynamique")
            elif s["fast"] < s["slow"]:
                sell(pair, "Tendance baissiere")

        value = equity()
        state["peak"] = max(state["peak"], value)

        if value <= state["peak"] * 0.90:
            state["paused"] = True

        if not state["paused"] and not errors:
            ranked = sorted(
                signals.items(),
                key=lambda item: item[1]["score"],
                reverse=True
            )

            for pair, signal in ranked:
                if len(state["positions"]) >= MAX_POSITIONS:
                    break
                if pair in state["positions"]:
                    continue
                if not signal["strategy"]:
                    continue
                if state["last_entry"].get(pair) == signal["candle"]:
                    continue
                buy(pair, signal)

        if state["paused"]:
            state["status"] = "Protection active - achats suspendus"
        elif errors:
            state["status"] = "Donnees incompletes - achats suspendus"
        else:
            state["status"] = "Simulation active"

        state["curve"].append({
            "date": now(),
            "capital": round(equity(), 4)
        })

        state["curve"] = state["curve"][-86400:]
        save()

def engine():
    while True:
        try:
            scan()
        except Exception as e:
            with lock:
                state["status"] = "Erreur : " + str(e)
        time.sleep(INTERVAL)

def snapshot():
    with lock:
        capital = equity()
        closed = [
            t for t in state["trades"]
            if t["action"] == "VENTE"
        ]
        wins = sum(t["profit"] > 0 for t in closed)

        return {
            "capital": round(capital, 2),
            "cash": round(state["cash"], 2),
            "resultat": round(capital-INITIAL, 2),
            "realise": round(state["realized"], 2),
            "latent": round(capital-INITIAL-state["realized"], 2),
            "ventes": len(closed),
            "winrate": round(wins/len(closed)*100, 1) if closed else None,
            "positions": [
                {
                    "crypto": pair,
                    "strategie": p["strategy"],
                    "investi": round(p["cost"], 2),
                    "resultat": round(liquidation(pair,p)-p["cost"], 2)
                }
                for pair,p in state["positions"].items()
            ],
            "transactions": state["trades"][-30:],
            "curve": state["curve"][-1440:],
            "statut": state["status"]
        }

PAGE = """
<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Alpha Trader V2</title>
<style>
body{background:#10141e;color:white;font-family:Arial;
padding:16px;max-width:850px;margin:auto}
.card{background:#202938;padding:18px;
border-radius:16px;margin:12px 0}
h1{color:#7da9ff}
.big{font-size:42px;font-weight:bold}
small{color:#aab6cc}
pre{white-space:pre-wrap;overflow-wrap:anywhere}
canvas{width:100%;height:180px}
</style>
</head>
<body>
<h1>ALPHA TRADER V2</h1>
<p>Kraken - Simulation uniquement</p>
<div class="card">
<small>Capital virtuel</small>
<div class="big" id="capital">--</div>
<p id="resultat"></p>
<p id="details"></p>
<p>Objectif experimental : 1000 EUR</p>
</div>
<div class="card" id="status"></div>
<div class="card">
<h3>Evolution du capital</h3>
<canvas id="chart" width="600" height="200"></canvas>
</div>
<div class="card">
<h3>Statistiques</h3>
<p id="stats"></p>
</div>
<div class="card">
<h3>Positions ouvertes</h3>
<pre id="positions"></pre>
</div>
<div class="card">
<h3>Transactions</h3>
<pre id="trades"></pre>
</div>
<script>
async function update(){
try{
const r=await fetch('/data',{cache:'no-store'});
const d=await r.json();
const el=id=>document.getElementById(id);
el('capital').textContent=d.capital.toFixed(2)+' EUR';
el('resultat').textContent='Resultat : '+d.resultat+' EUR';
el('resultat').style.color=d.resultat>=0?'#54d89b':'#ff7777';
el('details').textContent='Euros disponibles : '+d.cash;
el('status').textContent=d.statut;
el('stats').textContent=
'Gains realises : '+d.realise+' EUR | Latents : '+d.latent+
' EUR | Ventes : '+d.ventes+' | Reussite : '+
(d.winrate===null?'Non disponible':d.winrate+'%');
el('positions').textContent=JSON.stringify(d.positions,null,2);
el('trades').textContent=JSON.stringify(d.transactions,null,2);
const c=el('chart'),ctx=c.getContext('2d');
ctx.clearRect(0,0,c.width,c.height);
const a=d.curve.map(x=>x.capital);
if(a.length>1){
const lo=Math.min(...a,100);
const hi=Math.max(...a,100);
ctx.strokeStyle='#54d89b';
ctx.lineWidth=2;
ctx.beginPath();
a.forEach((v,i)=>{
const x=i/(a.length-1)*580+10;
const y=190-(v-lo)/Math.max(hi-lo,0.01)*170;
i===0?ctx.moveTo(x,y):ctx.lineTo(x,y);
});
ctx.stroke();
}
}catch(e){
document.getElementById('status').textContent='Connexion interrompue';
}
}
update();
setInterval(update,5000);
</script>
</body>
</html>
"""

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/data":
            body = json.dumps(snapshot()).encode()
            content = "application/json"
        else:
            body = PAGE.encode()
            content = "text/html; charset=utf-8"

        self.send_response(200)
        self.send_header("Content-Type", content)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

if __name__ == "__main__":
    save()
    threading.Thread(target=engine, daemon=True).start()
    port = int(os.environ.get("PORT", 8080))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
