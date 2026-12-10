from datetime import datetime
import hmac
import json
import os
import re
import sqlite3
import time
from urllib.parse import urlparse
from flask import Flask, jsonify, render_template_string, request
import requests

app = Flask(__name__)

# --- Configuration & Sécurité ---
SAFE_BASE_WALLET = os.getenv(
    "SAFE_BASE_WALLET", "0x0671C78D4D9905c680888D480B2bba24FFe45f76"
).strip()
ALCHEMY_BASE_RPC = os.getenv("ALCHEMY_BASE_RPC", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "").strip()
ORCHESTRATOR_API_KEY = os.getenv("ORCHESTRATOR_API_KEY", "").strip()
OWN_WEBHOOK_SECRET = os.getenv("OWN_WEBHOOK_SECRET", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_ID = os.getenv("TELEGRAM_ADMIN_ID", "").strip()
ORDERS_DB_PATH = os.getenv("ORDERS_DB_PATH", "/tmp/ecoautomone_orders.db").strip()

ERC20_TRANSFER_TOPIC0 = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)


def _expected_secret() -> str:
  return (ORCHESTRATOR_API_KEY or OWN_WEBHOOK_SECRET or "").strip()


def _provided_secret() -> str:
  auth = request.headers.get("Authorization", "")
  bearer = (
      auth.replace("Bearer ", "", 1).strip() if auth.startswith("Bearer ") else ""
  )
  return (
      bearer
      or request.headers.get("X-Webhook-Secret", "")
      or request.args.get("secret", "")
      or request.args.get("api_key", "")
  ).strip()


def is_authorized() -> bool:
  expected = _expected_secret()
  provided = _provided_secret()
  if not expected or not provided:
    return False
  return hmac.compare_digest(provided, expected)


# --- Base de données SQLite ---
def get_db():
  conn = sqlite3.connect(ORDERS_DB_PATH)
  conn.row_factory = sqlite3.Row
  conn.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT UNIQUE,
            customer_email TEXT,
            offer_title TEXT,
            delivery_type TEXT DEFAULT 'service_digital',
            amount_eur REAL DEFAULT 0.0,
            status TEXT DEFAULT 'EN_ATTENTE_PAIEMENT',
            tx_hash TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)
  conn.commit()
  return conn


# --- Notification Telegram ---
def notify_telegram(message: str) -> bool:
  if not TELEGRAM_BOT_TOKEN or not TELEGRAM_ADMIN_ID:
    return False
  try:
    res = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_ADMIN_ID, "text": message[:4000]},
        timeout=10,
    )
    return res.status_code == 200
  except Exception:
    return False


# --- Scan Web Léger pour l'Agent SEO & Visibilité ---
def scan_website_seo(target_url: str) -> dict:
  if not target_url:
    return {"scanned": False, "reason": "no_url"}
  parsed = urlparse(
      target_url if target_url.startswith("http") else f"https://{target_url}"
  )
  if parsed.scheme not in ("http", "https") or not parsed.netloc:
    return {"scanned": False, "reason": "invalid_url"}
  try:
    resp = requests.get(
        parsed.geturl(),
        headers={"User-Agent": "EcoAutomone-SEO-Audit/1.0"},
        timeout=8,
    )
    html = resp.text or ""
    title_m = re.search(
        r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL
    )
    desc_m = re.search(
        r'<meta[^>]*name=["\']description["\'][^>]*content=["\'](.*?)["\']',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    h1_m = re.findall(r"<h1[^>]*>(.*?)</h1>", html, re.IGNORECASE | re.DOTALL)
    return {
        "scanned": True,
        "url": parsed.geturl(),
        "http_status": resp.status_code,
        "title": re.sub(r"\s+", " ", title_m.group(1)).strip()[:140]
        if title_m
        else "",
        "meta_description": re.sub(r"\s+", " ", desc_m.group(1)).strip()[:220]
        if desc_m
        else "",
        "h1_count": len(h1_m),
        "html_kb": round(len(html.encode("utf-8")) / 1024, 1),
    }
  except Exception as exc:
    return {"scanned": False, "url": parsed.geturl(), "error": str(exc)[:120]}


# --- Déportation IA : Groq (rapide/structuré) + Gemini (analyse/rédaction) ---
def run_llm_task(system_prompt: str, user_prompt: str, provider: str = "auto") -> dict:
  chosen = (provider or "auto").lower()

  def call_groq():
    if not GROQ_API_KEY:
      return None
    r = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": "openai/gpt-oss-20b",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.3,
        },
        timeout=25,
    )
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    return {"provider": "groq", "output": content}

  def call_gemini():
    if not GOOGLE_API_KEY:
      return None
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={GOOGLE_API_KEY}"
    )
    r = requests.post(
        url,
        headers={"Content-Type": "application/json"},
        json={
            "contents": [
                {"parts": [{"text": f"{system_prompt}\n\n{user_prompt}"}]}
            ],
            "generationConfig": {"temperature": 0.3},
        },
        timeout=25,
    )
    r.raise_for_status()
    parts = (
        r.json()
        .get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [])
    )
    text = "\n".join(p.get("text", "") for p in parts if p.get("text"))
    return {"provider": "gemini", "output": text}

  try:
    if chosen == "gemini":
      res = call_gemini() or call_groq()
    elif chosen == "groq":
      res = call_groq() or call_gemini()
    else:
      res = call_groq() or call_gemini()
    if res:
      return {"ok": True, **res}
  except Exception as exc:
    return {"ok": False, "provider": chosen, "error": str(exc)[:180]}

  return {
      "ok": True,
      "provider": "local_fallback",
      "output": f"Plan exécuté pour : {user_prompt}",
  }


def _extract_erc20_recipients(logs: list) -> list:
  recipients = []
  for lg in logs or []:
    topics = lg.get("topics") or []
    if (
        len(topics) >= 3
        and (topics[0] or "").lower() == ERC20_TRANSFER_TOPIC0
    ):
      raw_to = (topics[2] or "").lower()
      if len(raw_to) >= 42:
        recipients.append("0x" + raw_to[-40:])
  return recipients


# --- Interface Web (Accueil + Pilotage) ---
HTML_PAGE = """<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>EcoAutomone Agency iA</title>
  <style>
    body { font-family: Arial, sans-serif; background: #0d1117; color: #e6edf3; margin: 0; padding: 20px; }
    .wrap { max-width: 860px; margin: 0 auto; }
    .card { background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 18px; margin-bottom: 16px; }
    .badges { display: flex; gap: 10px; flex-wrap: wrap; margin: 10px 0; }
    .badge { background: #1f6feb22; border: 1px solid #58a6ff66; color: #79c0ff; padding: 6px 10px; border-radius: 6px; font-size: 13px; font-weight: bold; }
    .visa { background: #ffffff; color: #1a1f71; border-color: #1a1f71; letter-spacing: 1px; }
    input, select, button { padding: 10px; border-radius: 6px; border: 1px solid #30363d; background: #0d1117; color: #e6edf3; margin: 4px 0; width: 100%; box-sizing: border-box; }
    button { background: #238636; border: none; font-weight: bold; cursor: pointer; }
    button:hover { background: #2ea043; }
    pre { background: #0d1117; padding: 12px; border-radius: 6px; overflow-x: auto; font-size: 12px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h2>EcoAutomone Agency iA — Centre Logistique & Paiements</h2>
      <p>Coffre Safe (Base Mainnet) : <strong>{{ safe_wallet }}</strong></p>
      <div class="badges">
        <span class="badge visa">VISA</span>
        <span class="badge">BASE MAINNET • SAFE</span>
        <span class="badge">ALCHEMY WEBHOOK DIRECT</span>
      </div>
    </div>

    <div class="card">
      <h3>1. Créer une commande (EN_ATTENTE_PAIEMENT)</h3>
      <input id="email" placeholder="Email client (ex: client@entreprise.com)" />
      <input id="offer" placeholder="Offre / Livraison (ex: Pack SEO + Site 3D / Équipement Chauffage)" />
      <input id="amount" type="number" step="0.01" value="150" placeholder="Montant EUR" />
      <button onclick="createOrder()">Enregistrer la commande</button>
    </div>

    <div class="card">
      <h3>2. Lancer un Agent Spécialisé</h3>
      <input id="secret" type="password" placeholder="Clé secrète (ORCHESTRATOR_API_KEY)" />
      <select id="agent">
        <option value="seo_visibility">Agent SEO & Visibilité (Scan web léger + Stratégie revenus)</option>
        <option value="web_3d_software">Agent Création Site Pro 3D & Logiciel</option>
        <option value="b2b_prospection">Agent Prospection B2B Entreprises</option>
        <option value="daily_trading">IA Trading Quotidien (Analyse & Gestion du risque)</option>
      </select>
      <input id="target" placeholder="URL site (pour SEO) ou besoin / paire / cible" />
      <button onclick="runAgent()">Exécuter l'agent</button>
      <pre id="out">Prêt.</pre>
    </div>
  </div>
  <script>
    async function createOrder() {
      const r = await fetch("/api/orders", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          customer_email: document.getElementById("email").value,
          offer_title: document.getElementById("offer").value,
          amount_eur: parseFloat(document.getElementById("amount").value || "0")
        })
      });
      document.getElementById("out").textContent = JSON.stringify(await r.json(), null, 2);
    }
    async function runAgent() {
      const secret = document.getElementById("secret").value;
      const r = await fetch("/api/webhook/orchestrator?secret=" + encodeURIComponent(secret), {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-Webhook-Secret": secret},
        body: JSON.stringify({
          agent: document.getElementById("agent").value,
          target: document.getElementById("target").value
        })
      });
      document.getElementById("out").textContent = JSON.stringify(await r.json(), null, 2);
    }
  </script>
</body>
</html>"""


@app.route("/", methods=["GET"])
def home():
  return (
      render_template_string(HTML_PAGE, safe_wallet=SAFE_BASE_WALLET),
      200,
  )


@app.route("/health", methods=["GET"])
def health():
  return (
      jsonify({
          "ok": True,
          "service": "ecoautomone-agency-ia-pro",
          "safe_wallet": SAFE_BASE_WALLET,
          "groq_ready": bool(GROQ_API_KEY),
          "gemini_ready": bool(GOOGLE_API_KEY),
          "alchemy_rpc_ready": bool(ALCHEMY_BASE_RPC),
          "telegram_ready": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_ADMIN_ID),
          "ts": datetime.utcnow().isoformat(),
      }),
      200,
  )


@app.route("/api/orders", methods=["GET", "POST"])
def api_orders():
  conn = get_db()
  if request.method == "GET":
    rows = conn.execute(
        "SELECT * FROM orders ORDER BY id DESC LIMIT 20"
    ).fetchall()
    return jsonify({"ok": True, "orders": [dict(r) for r in rows]}), 200

  data = request.get_json(force=True, silent=True) or {}
  order_id = f"CMD_{int(time.time())}"
  email = (data.get("customer_email") or "client@ecoautomone.local").strip()
  offer = (data.get("offer_title") or "Prestation EcoAutomone").strip()
  delivery_type = (data.get("delivery_type") or "service_et_livraison").strip()
  amount_eur = float(data.get("amount_eur") or 0.0)

  conn.execute(
      """
        INSERT INTO orders (order_id, customer_email, offer_title, delivery_type, amount_eur, status)
        VALUES (?, ?, ?, ?, ?, 'EN_ATTENTE_PAIEMENT')
        """,
      (order_id, email, offer, delivery_type, amount_eur),
  )
  conn.commit()
  notify_telegram(
      f"[COMMANDE EN ATTENTE]\nID : {order_id}\nOffre : {offer}\nMontant :"
      f" {amount_eur} EUR\nCoffre Safe : {SAFE_BASE_WALLET}"
  )
  return (
      jsonify({
          "ok": True,
          "order_id": order_id,
          "status": "EN_ATTENTE_PAIEMENT",
          "safe_wallet": SAFE_BASE_WALLET,
      }),
      201,
  )


@app.route("/api/payments/safe/verify", methods=["POST"])
def api_payments_safe_verify():
  data = request.get_json(force=True, silent=True) or {}
  tx_hash = (data.get("tx_hash") or "").strip()
  if not tx_hash.startswith("0x") or len(tx_hash) < 10:
    return (
        jsonify({
            "ok": False,
            "status": "invalid_tx_hash",
            "error": "Hash invalide (0x...)",
        }),
        400,
    )
  if not ALCHEMY_BASE_RPC:
    return (
        jsonify({
            "ok": False,
            "status": "pending_config",
            "error": "ALCHEMY_BASE_RPC manquant",
        }),
        400,
    )

  rpc_resp = requests.post(
      ALCHEMY_BASE_RPC,
      json={
          "jsonrpc": "2.0",
          "id": 1,
          "method": "eth_getTransactionReceipt",
          "params": [tx_hash],
      },
      timeout=20,
  )
  if rpc_resp.status_code >= 400:
    return (
        jsonify({
            "ok": False,
            "status": "rpc_error",
            "detail": rpc_resp.text[:300],
        }),
        502,
    )

  receipt = (rpc_resp.json() or {}).get("result")
  if not receipt:
    return (
        jsonify({
            "ok": False,
            "status": "pending_or_not_found",
            "tx_hash": tx_hash,
        }),
        202,
    )

  tx_ok = receipt.get("status") == "0x1"
  to_addr = (receipt.get("to") or "").lower()
  expected_safe = SAFE_BASE_WALLET.lower()
  erc20_recipients = _extract_erc20_recipients(receipt.get("logs"))
  matches_native = bool(expected_safe and to_addr == expected_safe)
  matches_erc20 = bool(expected_safe and expected_safe in erc20_recipients)
  matches_safe = matches_native or matches_erc20

  if tx_ok and matches_safe:
    notify_telegram(f"[SAFE VÉRIFIÉ] TX {tx_hash} | Vers Safe: True")

  return (
      jsonify({
          "ok": True,
          "tx_hash": tx_hash,
          "tx_success": tx_ok,
          "to_address": receipt.get("to"),
          "matches_native": matches_native,
          "matches_erc20": matches_erc20,
          "matches_safe_wallet": matches_safe,
          "ts": datetime.utcnow().isoformat(),
      }),
      200,
  )


@app.route("/api/webhook/orchestrator", methods=["POST"])
def api_webhook_orchestrator():
  if not is_authorized():
    return jsonify({"ok": False, "error": "unauthorized"}), 401

  payload = request.get_json(silent=True) or {}
  agent = (
      payload.get("agent") or payload.get("pole") or "seo_visibility"
  ).strip()
  target = (
      payload.get("target")
      or payload.get("url")
      or payload.get("need")
      or ""
  ).strip()
  provider = (payload.get("provider") or "auto").strip()

  seo_scan = (
      scan_website_seo(target)
      if agent == "seo_visibility"
      else {"scanned": False}
  )

  sys_prompts = {
      "seo_visibility": (
          "Tu es l'Agent SEO & Visibilité d'EcoAutomone Agency iA. Fournis un"
          " diagnostic concret et un plan de monétisation/revenus."
      ),
      "web_3d_software": (
          "Tu es l'Agent Création Web 3D & Logiciel d'EcoAutomone Agency iA."
          " Donne une architecture claire, livrables et estimation."
      ),
      "b2b_prospection": (
          "Tu es l'Agent Prospection B2B d'EcoAutomone Agency iA. Donne un"
          " angle d'attaque clair, message et plan de suivi."
      ),
      "daily_trading": (
          "Tu es l'IA d'Analyse Trading Quotidien d'EcoAutomone Agency iA."
          " Analyse les scénarios et les règles strictes de gestion du risque"
          " (jamais de conseil financier garanti)."
      ),
  }
  prompt_context = (
      f"Agent : {agent}\nCible/Demande : {target}\nScan SEO : {json.dumps(seo_scan, ensure_ascii=False)}"
  )
  llm_res = run_llm_task(
      sys_prompts.get(
          agent, "Tu es l'orchestrateur d'EcoAutomone Agency iA."
      ),
      prompt_context,
      provider=provider,
  )

  run_id = f"orch_{int(time.time())}"
  notify_telegram(
      f"[ORCHESTRATEUR {run_id}] Agent: {agent} | Cible: {target or 'N/A'}"
  )
  return (
      jsonify({
          "ok": True,
          "run_id": run_id,
          "agent": agent,
          "seo_scan": seo_scan,
          "ai": llm_res,
      }),
      202,
  )


@app.route("/api/webhook/alchemy", methods=["POST"])
def api_webhook_alchemy():
  if not is_authorized():
    return jsonify({"ok": False, "error": "unauthorized"}), 401

  payload = request.get_json(silent=True) or {}
  activities = (payload.get("event") or {}).get("activity") or []
  safe_addr = (
      os.getenv("SAFE_BASE_WALLET") or SAFE_BASE_WALLET or ""
  ).strip().lower()

  matched = []
  for act in activities:
    to_addr = (act.get("toAddress") or "").strip().lower()
    tx_hash = (act.get("hash") or "").strip()
    if tx_hash and safe_addr and to_addr == safe_addr:
      matched.append({
          "hash": tx_hash,
          "asset": act.get("asset") or "TOKEN",
          "value": act.get("value") or 0,
          "from": act.get("fromAddress") or "",
      })

  if not matched:
    return (
        jsonify({
            "ok": True,
            "ignored": True,
            "reason": "no_matching_safe_transfer",
        }),
        200,
    )

  tx = matched[0]
  tx_hash = tx["hash"]
  conn = get_db()
  row = conn.execute(
      """
        SELECT order_id, customer_email, offer_title, amount_eur
        FROM orders
        WHERE status = 'EN_ATTENTE_PAIEMENT'
        ORDER BY id DESC LIMIT 1
        """
  ).fetchone()

  if row:
    conn.execute(
        """
            UPDATE orders
            SET status = 'PAYEE_ET_LIVREE', tx_hash = ?, updated_at = datetime('now')
            WHERE order_id = ?
            """,
        (tx_hash, row["order_id"]),
    )
    conn.commit()
    notify_telegram(
        f"[PAIEMENT REÇU EN DIRECT - ALCHEMY]\nCommande : {row['order_id']}"
        f" ({row['offer_title']})\nReçu : {tx['value']} {tx['asset']}\nTx Hash"
        f" : {tx_hash}\nStatut : PAYEE_ET_LIVREE"
    )
    return (
        jsonify({
            "ok": True,
            "order_id": row["order_id"],
            "status": "PAYEE_ET_LIVREE",
            "tx": tx,
        }),
        200,
    )

  notify_telegram(
      f"[TRANSFERT SAFE DÉTECTÉ - ALCHEMY]\nReçu : {tx['value']}"
      f" {tx['asset']}\nDe : {tx['from']}\nTx Hash : {tx_hash}\n(Aucune"
      " commande EN_ATTENTE_PAIEMENT en cours)"
  )
  return (
      jsonify({"ok": True, "status": "detected_no_pending_order", "tx": tx}),
      200,
  )

import json
import os
from flask import Flask, jsonify, request

# 1. HAUT : variables et client
app = Flask(__name__)
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()
SAFE_BASE_WALLET = os.getenv("SAFE_BASE_WALLET", "").strip()


# 2. MILIEU : fonctions et routes (TOUJOURS AVANT if __name__ == "__main__":)
def build_cashflow_rapide_prompts(need: str, promo_info: dict, safe_wallet: str):
  system_prompt = (
      "Tu es le moteur d'exécution autonome CASHFLOW_RAPIDE d'EcoAutomone"
      " Agency IA. Réponds UNIQUEMENT en JSON valide avec les clés :"
      " 'offre', 'message_telegram', 'plan_action'."
  )
  user_prompt = (
      f"Mission CASHFLOW_RAPIDE : {need}\n"
      f"Promo : {json.dumps(promo_info, ensure_ascii=False)}\n"
      f"Coffre Safe : {safe_wallet}"
  )
  return system_prompt, user_prompt


def run_cashflow_rapide_ai(
    groq_client, need: str, promo_info: dict, safe_wallet: str
):
  system_prompt, user_prompt = build_cashflow_rapide_prompts(
      need, promo_info, safe_wallet
  )
  if not groq_client:
    return {
        "ok": False,
        "provider": "groq",
        "model": GROQ_MODEL,
        "error": "GROQ_API_KEY non configurée",
    }
  try:
    res = groq_client.chat.completions.create(
        model=GROQ_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        response_format={"type": "json_object"},
        temperature=0.25,
    )
    parsed = json.loads(res.choices[0].message.content or "{}")
    return {
        "ok": True,
        "provider": "groq",
        "model": GROQ_MODEL,
        "offre": parsed.get("offre", {}),
        "message_telegram": parsed.get("message_telegram", ""),
        "plan_action": parsed.get("plan_action", []),
    }
  except Exception as exc:
    return {
        "ok": False,
        "provider": "groq",
        "model": GROQ_MODEL,
        "error": str(exc),
    }


# Ici restent tes autres routes existantes (/health, /api/orders, /api/webhook/alchemy, /api/webhook/orchestrator...)


# 3. TOUT EN BAS : porte du serveur
if __name__ == "__main__":
  app.run(host="0.0.0.0", port=int(os.getenv("PORT", 8080)))

if __name__ == "__main__":
  port = int(os.getenv("PORT", "5000"))
  app.run(host="0.0.0.0", port=port)
