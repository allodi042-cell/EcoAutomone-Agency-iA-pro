import importlib
import subprocess
import sys


def ensure_dependencies(packages):
    for import_name, pip_spec in packages:
        try:
            importlib.import_module(import_name)
        except ImportError:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", pip_spec])


ensure_dependencies([
    ("flask", "flask==3.1.0"),
    ("gunicorn", "gunicorn==23.0.0"),
    ("groq", "groq==0.18.0"),
    ("requests", "requests==2.32.3"),
    ("apscheduler", "APScheduler==3.10.4"),
])

import hashlib
import hmac
import json
import os
import threading
import time
from datetime import datetime
from flask import Flask, jsonify, request
from groq import Groq
import requests

try:
    from apscheduler.schedulers.background import BackgroundScheduler
    HAS_APSCHEDULER = True
except ImportError:
    HAS_APSCHEDULER = False

app = Flask(__name__)

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
OWN_WEBHOOK_SECRET = os.getenv("OWN_WEBHOOK_SECRET", "").strip()
ORCHESTRATOR_API_KEY = os.getenv("ORCHESTRATOR_API_KEY", "").strip()
SAFE_BASE_WALLET = os.getenv("SAFE_BASE_WALLET", "").strip()
ALCHEMY_BASE_RPC = os.getenv("ALCHEMY_BASE_RPC", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_ID = os.getenv("TELEGRAM_ADMIN_ID", "").strip()

MODEL_NAME = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
MIN_MARGIN_PCT = float(os.getenv("MIN_MARGIN_PCT", "35.0"))
MAX_REQS_PER_MINUTE = int(os.getenv("MAX_REQS_PER_MINUTE", "30"))
DEDUP_COOLDOWN_SEC = int(os.getenv("DEDUP_COOLDOWN_SEC", "30"))
BATCH_SIZE = int(os.getenv("ORCHESTRATOR_BATCH_SIZE", "4"))
CRON_INTERVAL_HOURS = int(os.getenv("CRON_INTERVAL_HOURS", "6"))

ERC20_TRANSFER_TOPIC0 = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

# --- BLOC SOCIAL 1 : Configuration des 3 comptes ---
SOCIAL_ACCOUNTS = {
    "facebook": {
        "handle": "Facebook EcoAutomone",
        "url": os.getenv(
            "SOCIAL_FACEBOOK_URL",
            "https://www.facebook.com/share/1EJKxkoSN5/",
        ).strip(),
        "format": "Publication claire et engageante avec appel à l'action",
    },
    "tiktok": {
        "handle": "@ecoautomoneagencyiapro",
        "url": os.getenv(
            "SOCIAL_TIKTOK_URL",
            "https://www.tiktok.com/@ecoautomoneagencyiapro",
        ).strip(),
        "format": "Script vidéo court (accroche 0-3s, démonstration simple, CTA)",
    },
    "instagram": {
        "handle": "@ecoautomoneagencyia",
        "url": os.getenv(
            "SOCIAL_INSTAGRAM_URL",
            "https://www.instagram.com/ecoautomoneagencyia?knvt=MTlkM2g1Ynk4MXI4YQ=",
        ).strip(),
        "format": "Carrousel ou Reel concis + légende structurée",
    },
}

POLE_CONFIG = {
    "CASHFLOW_RAPIDE": {
        "sheet": "CASHFLOW_16_AGENTS",
        "max_agents_per_run": 2,
        "role": (
            "Couloir Cash-Flow Rapide (16 agents) : micro-offres express,"
            " promos/réductions rentables, rotation tendances sans toucher aux"
            " autres couloirs."
        ),
    },
    "ECOSYSTEM_B2B": {
        "sheet": "ECOSYSTEM_B2B",
        "max_agents_per_run": 3,
        "role": (
            "Couloir Écosystème B2B (15 agents) : sites pro, BTP/Immo,"
            " audio/vidéo courts, grandes marques, jeux 3D, formations,"
            " abonnements et upsell arbitral."
        ),
    },
    "ECOMMERCE_AUTO": {
        "sheet": "ECOMMERCE_AUTO",
        "max_agents_per_run": 2,
        "role": (
            "Couloir E-Commerce Autonome (9 agents) : niches, marges > 40 %,"
            " drops co-branding, aperçu 3D, promos contrôlées, relances et"
            " formations."
        ),
    },
}

POLE_ORDER = ["CASHFLOW_RAPIDE", "ECOSYSTEM_B2B", "ECOMMERCE_AUTO"]

_rate_lock = threading.Lock()
_req_timestamps = []
_recent_dedup = {}
_execution_logs = []
_payment_records = []


def record_log(entry: dict) -> None:
    with _rate_lock:
        _execution_logs.append(entry)
        if len(_execution_logs) > 100:
            _execution_logs.pop(0)


def record_payment(entry: dict) -> None:
    with _rate_lock:
        _payment_records.append(entry)
        if len(_payment_records) > 100:
            _payment_records.pop(0)


def check_anti_overload(dedup_key: str):
    now = time.time()
    with _rate_lock:
        global _req_timestamps
        _req_timestamps = [t for t in _req_timestamps if now - t < 60]
        if len(_req_timestamps) >= MAX_REQS_PER_MINUTE:
            return False, "Limite de requêtes par minute atteinte (anti-surcharge)"
        _req_timestamps.append(now)

        expired = [k for k, ts in _recent_dedup.items() if now - ts > DEDUP_COOLDOWN_SEC]
        for k in expired:
            del _recent_dedup[k]

        if dedup_key in _recent_dedup:
            return False, "Requête identique déjà traitée récemment (anti-doublon)"
        _recent_dedup[dedup_key] = now

    return True, "OK"


def compute_profitable_promo(price_eur: float, cost_eur: float, requested_discount_pct: float):
    price_eur = max(float(price_eur), 1.0)
    cost_eur = max(float(cost_eur), 0.0)
    requested_discount_pct = max(0.0, min(float(requested_discount_pct), 80.0))

    min_allowed_price = cost_eur / max(0.05, (1.0 - MIN_MARGIN_PCT / 100.0))
    max_discount_allowed_pct = max(0.0, (1.0 - min_allowed_price / price_eur) * 100.0)

    if requested_discount_pct <= max_discount_allowed_pct and requested_discount_pct > 0:
        final_discount = round(requested_discount_pct, 1)
        promo_mode = "REDUCTION_DIRECTE_RENTABLE"
        bonus_offer = "Accès rapide inclus"
    elif max_discount_allowed_pct >= 5.0 and requested_discount_pct > 0:
        final_discount = round(max_discount_allowed_pct, 1)
        promo_mode = "REDUCTION_PLAFONNEE_MARGE_PROTEGEE"
        bonus_offer = "Checklist / guide express offert"
    else:
        final_discount = 0.0
        promo_mode = "BONUS_VALEUR_AJOUTEE_SANS_CASSE_PRIX"
        bonus_offer = "Formation IA bonus + priorité de livraison offerte"

    final_price = round(price_eur * (1.0 - final_discount / 100.0), 2)
    actual_margin_pct = round(((final_price - cost_eur) / final_price) * 100.0, 1) if final_price > 0 else 0.0

    return {
        "prix_initial_eur": round(price_eur, 2),
        "remise_appliquee_pct": final_discount,
        "prix_final_eur": final_price,
        "marge_estimee_pct": actual_margin_pct,
        "marge_plancher_pct": MIN_MARGIN_PCT,
        "mode_promo": promo_mode,
        "bonus_ajoute": bonus_offer,
    }


def compute_direct_safe_quote(amount_eur: float):
    amt = 10.0 if float(amount_eur) == 10.0 else 5.0
    fee = 0.15 if amt == 5.0 else 0.20
    total = round(amt + fee, 2)
    return {
        "montant_eur": amt,
        "frais_estimes_eur": fee,
        "total_estime_eur": total,
        "rail": "Direct Coffre Safe / Multi-portefeuilles (Sans Stripe)",
        "safe_wallet": SAFE_BASE_WALLET or "Non configuré",
        "safe_wallet_configured": bool(SAFE_BASE_WALLET),
        "alchemy_rpc_configured": bool(ALCHEMY_BASE_RPC),
    }


def _extract_candidate_secret(req) -> str:
    auth = req.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    x_api_key = req.headers.get("x-api-key", "").strip()
    if x_api_key:
        return x_api_key
    webhook_secret = req.headers.get("X-Webhook-Secret", "").strip()
    if webhook_secret:
        return webhook_secret
    return (req.args.get("secret") or "").strip()


def verify_secret(req) -> bool:
    allowed_secrets = [s for s in (ORCHESTRATOR_API_KEY, OWN_WEBHOOK_SECRET) if s]
    if not allowed_secrets:
        return False
    provided = _extract_candidate_secret(req)
    if not provided:
        return False
    return any(hmac.compare_digest(provided, expected) for expected in allowed_secrets)


def notify_telegram(msg: str) -> None:
    if TELEGRAM_BOT_TOKEN and TELEGRAM_ADMIN_ID:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_ADMIN_ID, "text": msg[:4000]},
                timeout=5,
            )
        except Exception:
            pass


def _extract_erc20_recipients(logs: list) -> list:
    recipients = []
    for lg in logs or []:
        topics = lg.get("topics") or []
        if len(topics) >= 3 and (topics[0] or "").lower() == ERC20_TRANSFER_TOPIC0:
            raw_to = (topics[2] or "").lower()
            if len(raw_to) >= 42:
                recipients.append("0x" + raw_to[-40:])
    return recipients


@app.route("/", methods=["GET"])
def index_ui():
    return """<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>EcoAutomone Agency IA — Paiement Carte &amp; Crypto</title>
  <style>
    body { font-family: Arial, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 14px; }
    .wrap { max-width: 600px; margin: 12px auto; display: flex; flex-direction: column; gap: 14px; }
    .box { background: #1e293b; border: 1px solid #334155; border-radius: 14px; padding: 18px; }
    h1 { font-size: 20px; margin: 0 0 6px; }
    h2 { font-size: 15px; margin: 0 0 8px; color: #93c5fd; }
    p { color: #cbd5e1; font-size: 13px; line-height: 1.45; margin: 6px 0; }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin: 10px 0; }
    .pill { background: #0f172a; border: 1px solid #334155; border-radius: 8px; padding: 8px 10px; font-size: 12px; color: #e2e8f0; }
    .trust-strip { display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0 14px; }
    .trust-badge { display: inline-flex; align-items: center; gap: 6px; background: #0f172a; border: 1px solid #475569; border-radius: 999px; padding: 6px 12px; font-size: 12px; font-weight: bold; color: #f8fafc; }
    .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
    .dot-blue { background: #38bdf8; }
    .dot-green { background: #22c55e; }
    .dot-purple { background: #a855f7; }
    .dot-amber { background: #f59e0b; }
    .amounts { display: flex; gap: 10px; margin: 12px 0; }
    .amt-btn { flex: 1; padding: 10px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-weight: bold; cursor: pointer; }
    .amt-btn.active { background: #2563eb; border-color: #3b82f6; }
    .act-btn { width: 100%; padding: 11px; margin-top: 8px; border: none; border-radius: 10px; font-size: 14px; font-weight: bold; cursor: pointer; }
    .card-btn { background: #16a34a; color: #ffffff; }
    .safe-btn { background: #7c3aed; color: #ffffff; }
    .verify-btn { background: #0284c7; color: #ffffff; }
    .orch-btn { background: #0d9488; color: #ffffff; }
    .sec-btn { padding: 9px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-weight: bold; cursor: pointer; font-size: 12px; }
    .row-btns { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
    label { display: block; font-size: 12px; color: #94a3b8; margin-top: 10px; margin-bottom: 4px; }
    input, select { width: 100%; box-sizing: border-box; padding: 9px 10px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 13px; }
    pre { background: #090d16; border: 1px solid #334155; border-radius: 8px; padding: 12px; font-size: 12px; color: #e2e8f0; white-space: pre-wrap; word-break: break-word; max-height: 280px; overflow-y: auto; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="box">
      <h1>EcoAutomone Agency IA</h1>
      <p>Orchestrateur autonome (40 agents sur 3 pôles), génération sociale (Facebook, TikTok, Instagram) &amp; paiement 1 clic par carte ou cryptomonnaie.</p>
      <div class="grid-2">
        <div class="pill"><strong>Pôles :</strong> 3 (16 + 15 + 9 agents)</div>
        <div class="pill"><strong>Réseaux :</strong> FB · TikTok · IG</div>
        <div class="pill"><strong>Modes :</strong> Carte &amp; Crypto Safe</div>
        <div class="pill"><strong>Alertes :</strong> Bot Telegram</div>
      </div>
    </div>

    <div class="box">
      <h2>1. Paiement 1 Clic — Carte bancaire &amp; Cryptomonnaies</h2>
      <div class="trust-strip" aria-label="Moyens de paiement disponibles">
        <span class="trust-badge"><span class="dot dot-blue"></span>Carte bancaire</span>
        <span class="trust-badge"><span class="dot dot-green"></span>USDC</span>
        <span class="trust-badge"><span class="dot dot-amber"></span>USDT</span>
        <span class="trust-badge"><span class="dot dot-purple"></span>Safe Wallet</span>
      </div>

      <div class="amounts">
        <button type="button" class="amt-btn active" id="btn-5" onclick="selectAmount(5)">Offre 5 €</button>
        <button type="button" class="amt-btn" id="btn-10" onclick="selectAmount(10)">Offre 10 €</button>
      </div>
      <p id="quote-line">Chargement du devis...</p>

      <button type="button" class="act-btn card-btn" onclick="selectCardOption()">
        1 clic Carte bancaire
      </button>
      <button type="button" class="act-btn safe-btn" onclick="prepareSafeIntent()">
        1 clic Cryptomonnaies / Coffre Safe
      </button>

      <label for="tx-hash-input">Hash de transaction (0x...) à vérifier on-chain</label>
      <input id="tx-hash-input" type="text" placeholder="0x..." />
      <button type="button" class="act-btn verify-btn" onclick="verifySafeTx()">
        Vérifier la transaction Safe &amp; notifier Telegram
      </button>
    </div>

    <div class="box">
      <h2>2. Pilote Orchestrateur &amp; Réseaux Sociaux</h2>
      <label for="secret-input">Clé secrète (OWN_WEBHOOK_SECRET / ORCHESTRATOR_API_KEY)</label>
      <input id="secret-input" type="password" placeholder="Colle ta clé secrète pour exécuter..." />

      <label for="pole-select">Pôle à activer</label>
      <select id="pole-select">
        <option value="CASHFLOW_RAPIDE">CASHFLOW_RAPIDE (16 agents)</option>
        <option value="ECOSYSTEM_B2B">ECOSYSTEM_B2B (15 agents)</option>
        <option value="ECOMMERCE_AUTO">ECOMMERCE_AUTO (9 agents)</option>
      </select>

      <label for="platform-select">Réseau social cible</label>
      <select id="platform-select">
        <option value="">Aucun (exécution pôle seule)</option>
        <option value="tiktok">TikTok (@ecoautomoneagencyiapro)</option>
        <option value="instagram">Instagram (@ecoautomoneagencyia)</option>
        <option value="facebook">Facebook EcoAutomone</option>
      </select>

      <label for="need-input">Mission / offre à exécuter</label>
      <input id="need-input" type="text" value="Action autonome 1 clic carte &amp; crypto dès 5 €" />

      <button type="button" class="act-btn orch-btn" onclick="runOrchestrator()">
        Lancer l'orchestrateur (/api/webhook/orchestrator)
      </button>

      <div class="row-btns">
        <button type="button" class="sec-btn" onclick="checkHealth()">État (/health)</button>
        <button type="button" class="sec-btn" onclick="loadLogs()">Logs récents</button>
        <button type="button" class="sec-btn" onclick="loadPayments()">Historique paiements</button>
      </div>
    </div>

    <div class="box">
      <h2>3. Console de sortie</h2>
      <pre id="output-box">Prêt. Choisis un montant ou lance une action.</pre>
    </div>
  </div>

  <script>
    let amountEur = 5;

    async function refreshQuote() {
      const r = await fetch("/api/payments/quote?amount_eur=" + amountEur);
      const data = await r.json();
      document.getElementById("quote-line").innerHTML =
        "Montant : <strong>" + data.montant_eur.toFixed(2) + " €</strong> | " +
        "Frais estimés : <strong>" + data.frais_estimes_eur.toFixed(2) + " €</strong> | " +
        "Total : <strong>" + data.total_estime_eur.toFixed(2) + " €</strong><br/>" +
        "Coffre Safe : <code>" + data.safe_wallet + "</code>";
      return data;
    }

    async function selectAmount(val) {
      amountEur = val;
      document.getElementById("btn-5").classList.toggle("active", val === 5);
      document.getElementById("btn-10").classList.toggle("active", val === 10);
      await refreshQuote();
    }

    async function selectCardOption() {
      const quote = await refreshQuote();
      document.getElementById("output-box").textContent = JSON.stringify({
        option: "carte_bancaire",
        montant_eur: quote.montant_eur,
        frais_estimes_eur: quote.frais_estimes_eur,
        total_estime_eur: quote.total_estime_eur,
        statut: "Visuel actif — option carte affichée ; le flux Crypto / Safe est actif ci-dessous."
      }, null, 2);
    }

    async function prepareSafeIntent() {
      const box = document.getElementById("output-box");
      box.textContent = "Préparation de l'intention Safe...";
      const r = await fetch("/api/payments/safe/intent", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ amount_eur: amountEur })
      });
      const data = await r.json();
      box.textContent = JSON.stringify(data, null, 2);
    }

    async function verifySafeTx() {
      const txHash = document.getElementById("tx-hash-input").value.trim();
      const box = document.getElementById("output-box");
      box.textContent = "Vérification on-chain en cours...";
      const r = await fetch("/api/payments/safe/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ amount_eur: amountEur, tx_hash: txHash })
      });
      const data = await r.json();
      box.textContent = JSON.stringify(data, null, 2);
    }

    function getAuthHeaders() {
      const secret = document.getElementById("secret-input").value.trim();
      const h = { "Content-Type": "application/json" };
      if (secret) {
        h["Authorization"] = "Bearer " + secret;
        h["x-api-key"] = secret;
        h["X-Webhook-Secret"] = secret;
      }
      return h;
    }

    async function runOrchestrator() {
      const box = document.getElementById("output-box");
      const pole = document.getElementById("pole-select").value;
      const platform = document.getElementById("platform-select").value;
      const need = document.getElementById("need-input").value.trim() || "Action autonome";
      const payload = { pole, need, prix_eur: amountEur, cout_eur: 1, remise_pct: 0 };
      if (platform) payload.platform = platform;

      box.textContent = "Déclenchement de l'orchestrateur...";
      try {
        const r = await fetch("/api/webhook/orchestrator", {
          method: "POST",
          headers: getAuthHeaders(),
          body: JSON.stringify(payload)
        });
        const txt = await r.text();
        box.textContent = "HTTP " + r.status + "\\n" + txt;
      } catch (e) {
        box.textContent = "Erreur : " + e.message;
      }
    }

    async function checkHealth() {
      const box = document.getElementById("output-box");
      const r = await fetch("/health");
      box.textContent = "HTTP " + r.status + "\\n" + await r.text();
    }

    async function loadLogs() {
      const box = document.getElementById("output-box");
      const r = await fetch("/api/orchestrator/logs", { headers: getAuthHeaders() });
      box.textContent = "HTTP " + r.status + "\\n" + await r.text();
    }

    async function loadPayments() {
      const box = document.getElementById("output-box");
      const r = await fetch("/api/payments/records", { headers: getAuthHeaders() });
      box.textContent = "HTTP " + r.status + "\\n" + await r.text();
    }

    refreshQuote();
  </script>
</body>
</html>""", 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/api/payments/quote", methods=["GET"])
def api_payments_quote():
    amount_eur = request.args.get("amount_eur", "5")
    return jsonify(compute_direct_safe_quote(amount_eur)), 200


@app.route("/api/payments/safe/intent", methods=["POST"])
def api_payments_safe_intent():
    data = request.get_json(force=True, silent=True) or {}
    quote = compute_direct_safe_quote(data.get("amount_eur", 5))
    if not SAFE_BASE_WALLET:
        return jsonify({
            "status": "pending_config",
            "reason": "SAFE_BASE_WALLET non configuré sur Render",
            "quote": quote,
        }), 200
    intent_id = f"safe_{int(time.time())}"
    return jsonify({
        "status": "ready",
        "intent_id": intent_id,
        "network": "base",
        "safe_wallet": SAFE_BASE_WALLET,
        "quote": quote,
        "instructions": "Envoie le règlement vers safe_wallet puis soumets le tx_hash (0x...) pour vérification.",
    }), 200


@app.route("/api/payments/safe/verify", methods=["POST"])
def api_payments_safe_verify():
    data = request.get_json(force=True, silent=True) or {}
    tx_hash = (data.get("tx_hash") or "").strip()
    quote = compute_direct_safe_quote(data.get("amount_eur", 5))
    if not tx_hash.startswith("0x") or len(tx_hash) < 10:
        return jsonify({"status": "invalid_tx_hash", "error": "Fournis un hash de transaction valide (0x...)"}), 400
    if not ALCHEMY_BASE_RPC:
        return jsonify({"status": "pending_config", "error": "ALCHEMY_BASE_RPC manquant pour vérifier on-chain"}), 400

    rpc_resp = requests.post(
        ALCHEMY_BASE_RPC,
        json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_hash]},
        timeout=15,
    )
    if rpc_resp.status_code >= 400:
        return jsonify({"status": "rpc_error", "detail": rpc_resp.text}), 502

    receipt = (rpc_resp.json() or {}).get("result")
    if not receipt:
        return jsonify({"status": "pending_or_not_found", "tx_hash": tx_hash}), 202

    tx_ok = receipt.get("status") == "0x1"
    to_addr = (receipt.get("to") or "").lower()
    expected_safe = SAFE_BASE_WALLET.lower()
    erc20_recipients = _extract_erc20_recipients(receipt.get("logs"))
    matches_native = bool(expected_safe and to_addr == expected_safe)
    matches_erc20 = bool(expected_safe and expected_safe in erc20_recipients)
    matches_safe = matches_native or matches_erc20

    record = {
        "rail": "direct_safe",
        "tx_hash": tx_hash,
        "tx_success": tx_ok,
        "to_address": receipt.get("to"),
        "erc20_recipients": erc20_recipients,
        "matches_native": matches_native,
        "matches_erc20": matches_erc20,
        "matches_safe_wallet": matches_safe,
        "quote": quote,
        "ts": datetime.utcnow().isoformat(),
    }
    record_payment(record)
    if tx_ok:
        mode_txt = "ERC-20" if matches_erc20 else ("ETH" if matches_native else "AUTRE")
        notify_telegram(
            f"[SAFE VÉRIFIÉ ({mode_txt})] TX {tx_hash[:14]}... | Vers Safe: {matches_safe} | Montant: {quote['montant_eur']} EUR"
        )
    return jsonify(record), 200


@app.route("/api/payments/records", methods=["GET"])
def api_payments_records():
    if not verify_secret(request):
        return jsonify({"error": "Unauthorized"}), 401
    with _rate_lock:
        recent = list(_payment_records[-20:])
    return jsonify({"count": len(recent), "payments": recent}), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "online",
        "service": "ecoautomone-agency-ia",
        "payment_provider": "direct_safe_only",
        "groq_ready": bool(groq_client),
        "secret_ready": bool(ORCHESTRATOR_API_KEY or OWN_WEBHOOK_SECRET),
        "safe_wallet_ready": bool(SAFE_BASE_WALLET),
        "alchemy_rpc_ready": bool(ALCHEMY_BASE_RPC),
        "scheduler_active": HAS_APSCHEDULER,
        "social_accounts": list(SOCIAL_ACCOUNTS.keys()),
        "min_margin_pct": MIN_MARGIN_PCT,
        "timestamp": datetime.utcnow().isoformat(),
    })


def run_isolated_pole(pole_name: str, payload: dict):
    if pole_name not in POLE_CONFIG:
        pole_name = "CASHFLOW_RAPIDE"

    cfg = POLE_CONFIG[pole_name]
    need = payload.get("need") or payload.get("offre") or "Action autonome standard"
    price_eur = payload.get("prix_eur", 97 if pole_name == "CASHFLOW_RAPIDE" else 290)
    cost_eur = payload.get("cout_eur", 15 if pole_name == "CASHFLOW_RAPIDE" else 55)
    discount_pct = payload.get("remise_pct", 15)

    # --- BLOC SOCIAL 2 : Détection du réseau cible ---
    platform_key = (payload.get("platform") or payload.get("reseau") or "").strip().lower()
    social_info = SOCIAL_ACCOUNTS.get(platform_key)

    dedup_raw = f"{pole_name}:{platform_key}:{need}:{price_eur}:{discount_pct}:{payload.get('batch_run', '')}"
    dedup_key = hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()
    allowed, overload_msg = check_anti_overload(dedup_key)
    if not allowed:
        entry = {"status": "throttled", "pole": pole_name, "reason": overload_msg, "ts": datetime.utcnow().isoformat()}
        record_log(entry)
        return entry

    promo_info = compute_profitable_promo(price_eur, cost_eur, discount_pct)

    social_system_rule = ""
    social_user_context = ""
    if social_info:
        social_system_rule = (
            " Ajoute aussi la clé JSON 'post_social' (texte prêt à publier, clair et sans promesse de gain garanti)."
        )
        social_user_context = (
            f" | Réseau cible : {platform_key} ({social_info['handle']} — {social_info['url']})"
            f" | Format : {social_info['format']}"
        )

    if groq_client:
        res = groq_client.chat.completions.create(
            model=MODEL_NAME,
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"Tu opères EXCLUSIVEMENT sur '{pole_name}' (feuille cible : {cfg['sheet']}). "
                        f"{cfg['role']} Sélectionne au maximum {cfg['max_agents_per_run']} agents ciblés. "
                        "Réponds en JSON avec les clés : agents_selectionnes, offre_ou_action, "
                        f"strategie_active, securite_statut, livrable.{social_system_rule}"
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Besoin : {need} | Promo calculée : {json.dumps(promo_info, ensure_ascii=False)} "
                        f"| Coffre Safe : {SAFE_BASE_WALLET}{social_user_context}"
                    ),
                },
            ],
            response_format={"type": "json_object"},
            temperature=0.3,
        )
        ai_data = json.loads(res.choices[0].message.content)
    else:
        ai_data = {
            "agents_selectionnes": [f"Agent_{pole_name}_01"],
            "offre_ou_action": need,
            "strategie_active": cfg["role"],
            "securite_statut": "Verifie - Couloir isole & anti-surcharge actifs",
            "livrable": f"Livrable prêt pour {cfg['sheet']}",
        }
        if social_info:
            ai_data["post_social"] = f"Brouillon {platform_key} ({social_info['handle']}) : {need}"

    result = {
        "status": "ok",
        "pole": pole_name,
        "feuille_cible": cfg["sheet"],
        "promo": promo_info,
        "securite_statut": "Verifie - Couloir isole & anti-surcharge actifs",
        **ai_data,
    }
    result["pole"] = pole_name
    result["feuille_cible"] = cfg["sheet"]
    if social_info:
        result["reseau_cible"] = platform_key
        result["compte_social"] = social_info["handle"]

    record_log({
        "status": "ok",
        "pole": pole_name,
        "feuille_cible": cfg["sheet"],
        "reseau_cible": platform_key or None,
        "offre_ou_action": result.get("offre_ou_action"),
        "ts": datetime.utcnow().isoformat(),
    })

    tg_msg = (
        f"[{pole_name} -> {cfg['sheet']}] Prix final: {promo_info['prix_final_eur']} EUR "
        f"(marge {promo_info['marge_estimee_pct']}%) | {result.get('offre_ou_action')}"
    )
    if social_info:
        post_raw = result.get("post_social", "")
        post_txt = json.dumps(post_raw, ensure_ascii=False) if isinstance(post_raw, (dict, list)) else str(post_raw)
        tg_msg += f"\n\n[{platform_key.upper()} - {social_info['handle']}]\n{post_txt[:1500]}"

    notify_telegram(tg_msg)
    return result


def run_orchestrator_batches(payload: dict, source: str = "android_webhook"):
    run_id = f"orch_{int(time.time())}"
    requested_poles = payload.get("poles")
    if isinstance(requested_poles, list) and requested_poles:
        targets = [p for p in requested_poles if p in POLE_CONFIG] or POLE_ORDER
    else:
        single_pole = payload.get("pole")
        targets = [single_pole] if single_pole in POLE_CONFIG else POLE_ORDER

    outcomes = []
    for i in range(0, len(targets), max(1, BATCH_SIZE)):
        batch = targets[i : i + max(1, BATCH_SIZE)]
        for pole in batch:
            sub_payload = {**payload, "pole": pole, "batch_run": run_id}
            try:
                res = run_isolated_pole(pole, sub_payload)
                outcomes.append({"pole": pole, "status": res.get("status", "ok")})
            except Exception as exc:
                err_msg = str(exc)
                record_log({"status": "error", "pole": pole, "error": err_msg, "ts": datetime.utcnow().isoformat()})
                outcomes.append({"pole": pole, "status": "error", "error": err_msg})
        time.sleep(0.5)

    errors = [o for o in outcomes if o.get("status") == "error"]
    record_log({
        "status": "batch_completed",
        "run_id": run_id,
        "source": source,
        "poles_traites": len(outcomes),
        "erreurs": len(errors),
        "ts": datetime.utcnow().isoformat(),
    })
    notify_telegram(
        f"[ORCHESTRATEUR {run_id} | {source}] Pôles traités: {len(outcomes)} | Erreurs: {len(errors)}"
    )


@app.route("/api/webhook/orchestrator", methods=["POST"])
def api_webhook_orchestrator():
    if not verify_secret(request):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(force=True, silent=True) or {}
    worker = threading.Thread(
        target=run_orchestrator_batches,
        args=(data, "android_webhook"),
        daemon=True,
    )
    worker.start()
    return jsonify({
        "status": "accepted",
        "endpoint": "/api/webhook/orchestrator",
        "batch_size": max(1, BATCH_SIZE),
        "poles_disponibles": POLE_ORDER,
        "reseaux_disponibles": list(SOCIAL_ACCOUNTS.keys()),
    }), 202


@app.route("/api/orchestrator/logs", methods=["GET"])
def api_orchestrator_logs():
    if not verify_secret(request):
        return jsonify({"error": "Unauthorized"}), 401
    with _rate_lock:
        recent = list(_execution_logs[-20:])
    return jsonify({"count": len(recent), "logs": recent}), 200


@app.route("/Execute", methods=["POST"])
def execute_make_router():
    if not verify_secret(request):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(force=True, silent=True) or {}
    pole = data.get("pole", "CASHFLOW_RAPIDE")
    if pole not in POLE_CONFIG:
        pole = "CASHFLOW_RAPIDE"
    return jsonify(run_isolated_pole(pole, data))


if HAS_APSCHEDULER:
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(
        lambda: run_orchestrator_batches({"need": "Cycle planifié autonome"}, "internal_cron"),
        trigger="interval",
        hours=max(1, CRON_INTERVAL_HOURS),
    )
    scheduler.start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
