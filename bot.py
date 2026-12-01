import os
import time
import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

PAIRS = ["XBTEUR", "ETHEUR", "SOLEUR"]
CAPITAL = 100.0
TARGET = 1000.0
FEE = 0.004
SLIPPAGE = 0.001
INTERVAL = 60

cash = CAPITAL
positions = {}
prices = {}
history = []
status = "Initialisation"
lock = threading.Lock()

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
    return [float(r[4]) for r in rows[:-1]], float(rows[-1][4])

def ema(values, period):
    value = sum(values[:period]) / period
    k = 2 / (period + 1)
    for price in values[period:]:
        value = price * k + value * (1 - k)
    return value

def scan():
    global cash, status
    for pair in PAIRS:
        try:
            closes, price = market(pair)
            if len(closes) < 60:
                continue

            fast = ema(closes, 12)
            slow = ema(closes, 48)

            with lock:
                prices[pair] = price

                if pair in positions:
                    p = positions[pair]
                    p["peak"] = max(p["peak"], price)

                    exit_signal = (
                        price <= p["entry"] * 0.97
                        or price <= p["peak"] * 0.975
                        or fast < slow
                    )

                    if exit_signal:
                        proceeds = (
                            p["qty"] * price
                            * (1 - SLIPPAGE) * (1 - FEE)
                        )
                        cash += proceeds
                        history.append({
                            "pair": pair,
                            "action": "VENTE",
                            "profit": round(proceeds - p["cost"], 2)
                        })
                        del positions[pair]

                elif cash >= 20 and len(positions) < 2:
                    signal = (
                        fast > slow
                        and closes[-1] > fast
                        and closes[-1] > closes[-5]
                    )

                    if signal:
                        amount = min(cash, CAPITAL * 0.4)
                        entry = price * (1 + SLIPPAGE)
                        qty = amount * (1 - FEE) / entry

                        cash -= amount
                        positions[pair] = {
                            "qty": qty,
                            "entry": entry,
                            "peak": price,
                            "cost": amount
                        }

                        history.append({
                            "pair": pair,
                            "action": "ACHAT",
                            "montant": round(amount, 2)
                        })

                status = "Simulation active"

        except Exception as e:
            with lock:
                status = f"Erreur {pair}: {e}"

def engine():
    while True:
        scan()
        time.sleep(INTERVAL)

def snapshot():
    with lock:
        equity = cash + sum(
            p["qty"] * prices.get(pair, p["entry"])
            * (1 - FEE) * (1 - SLIPPAGE)
            for pair, p in positions.items()
        )

        return {
            "mode": "SIMULATION",
            "capital": round(equity, 2),
            "euros": round(cash, 2),
            "objectif": TARGET,
            "resultat": round(equity - CAPITAL, 2),
            "positions": list(positions.keys()),
            "transactions": history[-20:],
            "statut": status
        }

PAGE = """
<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport"
content="width=device-width,initial-scale=1">
<title>Alpha Trader</title>
<style>
body{background:#10141e;color:white;
font-family:Arial;padding:20px}
.card{background:#202938;padding:20px;
border-radius:16px;margin:12px 0}
h1{color:#7da9ff}
.capital{font-size:36px;font-weight:bold}
pre{white-space:pre-wrap;overflow-wrap:anywhere}
</style>
</head>
<body>
<h1>ALPHA TRADER</h1>
<p>Kraken - Simulation automatique</p>
<div class="card">
Capital virtuel
<div class="capital" id="capital">--</div>
<p id="profit"></p>
Objectif expérimental : 1000 EUR
</div>
<div class="card" id="status"></div>
<div class="card">
<h3>Positions</h3>
<div id="positions"></div>
</div>
<div class="card">
<h3>Transactions</h3>
<pre id="history"></pre>
</div>
<script>
async function refresh(){
try{
const r=await fetch('/data');
const d=await r.json();
document.getElementById('capital').textContent=
d.capital.toFixed(2)+' EUR';
document.getElementById('profit').textContent=
'Resultat : '+d.resultat+' EUR';
document.getElementById('status').textContent=
d.statut;
document.getElementById('positions').textContent=
d.positions.join(', ') || 'Aucune';
document.getElementById('history').textContent=
JSON.stringify(d.transactions,null,2);
}catch(e){}
}
refresh();
setInterval(refresh,5000);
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
        self.end_headers()
        self.wfile.write(body)

if __name__ == "__main__":
    threading.Thread(
        target=engine, daemon=True
    ).start()

    port = int(os.environ.get("PORT", 8080))
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
