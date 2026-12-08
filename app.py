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
import secrets
import sqlite3
import threading
import time
from datetime import datetime
from urllib.parse import quote_plus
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

# Optionnel : URL d'on-ramp carte -> USDC personnalisée (sinon URL MoonPay/Transak Base par défaut)
ONRAMP_CHECKOUT_URL = os.getenv("ONRAMP_CHECKOUT_URL", "").strip()
EUR_TO_USDC_RATE = float(os.getenv("EUR_TO_USDC_RATE", "1.08"))
BASE_USDC_CONTRACT = os.getenv("BASE_USDC_CONTRACT", "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913").strip()
ORDERS_DB_PATH = os.getenv("ORDERS_DB_PATH", "/tmp/ecoautomone_orders.db").strip()

MODEL_NAME = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
MIN_MARGIN_PCT = float(os.getenv("MIN_MARGIN_PCT", "35.0"))
MAX_REQS_PER_MINUTE = int(os.getenv("MAX_REQS_PER_MINUTE", "30"))
DEDUP_COOLDOWN_SEC = int(os.getenv("DEDUP_COOLDOWN_SEC", "30"))
BATCH_SIZE = int(os.getenv("ORCHESTRATOR_BATCH_SIZE", "4"))
CRON_INTERVAL_HOURS = int(os.getenv("CRON_INTERVAL_HOURS", "6"))

ERC20_TRANSFER_TOPIC0 = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

OFFERS_CATALOG = {
    "PACK_5": {
        "id": "PACK_5",
        "title": "Pack Express IA — Démarrage Rapide",
        "default_price_eur": 5.0,
        "pole": "CASHFLOW_RAPIDE",
        "delivery_title": "Accès Pack Express IA + Templates Automation & Prompts",
        "delivery_note": "Activation immédiate : accès aux scripts d'automatisation et templates prêts à déployer.",
    },
    "PACK_10": {
        "id": "PACK_10",
        "title": "Pack Pro Multi-Pôles — Business & Réseaux",
        "default_price_eur": 10.0,
        "pole": "ECOSYSTEM_B2B",
        "delivery_title": "Accès Pack Pro Multi-Pôles + Formation IA Bonus & Priorité",
        "delivery_note": "Activation complète : accès aux 3 pôles (Cash-Flow, B2B, E-Commerce) + support prioritaire.",
    },
    "CUSTOM": {
        "id": "CUSTOM",
        "title": "Prestation / Mission IA sur-mesure",
        "default_price_eur": 25.0,
        "pole": "ECOSYSTEM_B2B",
        "delivery_title": "Accès Mission IA Sur-Mesure & Livrable Dédié",
        "delivery_note": "Activation de la mission personnalisée et génération du livrable dédié.",
    },
}

SOCIAL_ACCOUNTS = {
    "facebook": {
        "handle": "Facebook EcoAutomone",
        "url": os.getenv("SOCIAL_FACEBOOK_URL", "https://www.facebook.com/share/1EJKxkoSN5/").strip(),
        "format": "Publication claire et engageante avec appel à l'action",
    },
    "tiktok": {
        "handle": "@ecoautomoneagencyiapro",
        "url": os.getenv("SOCIAL_TIKTOK_URL", "https://www.tiktok.com/@ecoautomoneagencyiapro").strip(),
        "format": "Script vidéo court (accroche 0-3s, démonstration simple, CTA)",
    },
    "instagram": {
        "handle": "@ecoautomoneagencyia",
        "url": os.getenv("SOCIAL_INSTAGRAM_URL", "https://www.instagram.com/ecoautomoneagencyia?knvt=MTlkM2g1Ynk4MXI4YQ=").strip(),
        "format": "Carrousel ou Reel concis + légende structurée",
    },
}

POLE_CONFIG = {
    "CASHFLOW_RAPIDE": {
        "sheet": "CASHFLOW_16_AGENTS",
        "max_agents_per_run": 2,
        "role": "Couloir Cash-Flow Rapide (16 agents) : micro-offres express, promos/réductions rentables, rotation tendances.",
    },
    "ECOSYSTEM_B2B": {
        "sheet": "ECOSYSTEM_B2B",
        "max_agents_per_run": 3,
        "role": "Couloir Écosystème B2B (15 agents) : sites pro, BTP/Immo, audio/vidéo courts, formations, abonnements.",
    },
    "ECOMMERCE_AUTO": {
        "sheet": "ECOMMERCE_AUTO",
        "max_agents_per_run": 2,
        "role": "Couloir E-Commerce Autonome (9 agents) : niches, marges > 40 %, drops co-branding, aperçu 3D, relances.",
    },
}

POLE_ORDER = ["CASHFLOW_RAPIDE", "ECOSYSTEM_B2B", "ECOMMERCE_AUTO"]

_rate_lock = threading.Lock()
_req_timestamps = []
_recent_dedup = {}
_execution_logs = []
_payment_records = []


def init_orders_db():
    with sqlite3.connect(ORDERS_DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                customer_email TEXT NOT NULL,
                customer_contact TEXT,
                offer_id TEXT NOT NULL,
                offer_title TEXT NOT NULL,
                amount_eur REAL NOT NULL,
                total_eur REAL NOT NULL,
                amount_usdc REAL NOT NULL,
                payment_method TEXT NOT NULL,
                wallet_address TEXT,
                tx_hash TEXT,
                status TEXT NOT NULL,
                access_token TEXT NOT NULL,
                deliverable_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


init_orders_db()


def db_create_order(order: dict):
    with sqlite3.connect(ORDERS_DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, customer_email, customer_contact, offer_id, offer_title,
                amount_eur, total_eur, amount_usdc, payment_method, wallet_address,
                tx_hash, status, access_token, deliverable_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order["order_id"],
                order["customer_email"],
                order.get("customer_contact", ""),
                order["offer_id"],
                order["offer_title"],
                order["amount_eur"],
                order["total_eur"],
                order["amount_usdc"],
                order["payment_method"],
                order.get("wallet_address", ""),
                order.get("tx_hash", ""),
                order["status"],
                order["access_token"],
                json.dumps(order.get("deliverable") or {}, ensure_ascii=False),
                order["created_at"],
                order["updated_at"],
            ),
        )
        conn.commit()


def db_get_order(order_id: str):
    with sqlite3.connect(ORDERS_DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["deliverable"] = json.loads(d.pop("deliverable_json") or "{}")
        return d


def db_list_orders(limit: int = 30):
    with sqlite3.connect(ORDERS_DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["deliverable"] = json.loads(d.pop("deliverable_json") or "{}")
            out.append(d)
        return out


def db_mark_order_paid(order_id: str, tx_hash: str, wallet_address: str, deliverable: dict):
    now = datetime.utcnow().isoformat()
    with sqlite3.connect(ORDERS_DB_PATH) as conn:
        conn.execute(
            """
            UPDATE orders
            SET status = 'PAYEE_ET_LIVREE',
                tx_hash = ?,
                wallet_address = COALESCE(NULLIF(?, ''), wallet_address),
                deliverable_json = ?,
                updated_at = ?
            WHERE order_id = ?
            """,
            (tx_hash, wallet_address, json.dumps(deliverable, ensure_ascii=False), now, order_id),
        )
        conn.commit()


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


def build_onramp_card_url(total_eur: float, amount_usdc: float, email: str = "", order_id: str = "") -> str:
    if ONRAMP_CHECKOUT_URL:
        sep = "&" if "?" in ONRAMP_CHECKOUT_URL else "?"
        return (
            f"{ONRAMP_CHECKOUT_URL}{sep}walletAddress={quote_plus(SAFE_BASE_WALLET)}"
            f"&amountEur={total_eur}&amountUsdc={amount_usdc}&orderId={quote_plus(order_id)}"
        )
    if not SAFE_BASE_WALLET:
        return ""
    # Lien universel d'achat par carte -> USDC (Base) directement vers le coffre Safe
    base_url = (
        f"https://buy.moonpay.com/?currencyCode=usdc_base"
        f"&walletAddress={quote_plus(SAFE_BASE_WALLET)}"
        f"&baseCurrencyCode=eur"
        f"&baseCurrencyAmount={total_eur}"
    )
    if email:
        base_url += f"&email={quote_plus(email)}"
    if order_id:
        base_url += f"&externalTransactionId={quote_plus(order_id)}"
    return base_url


def compute_direct_safe_quote(amount_eur, email: str = "", order_id: str = ""):
    try:
        amt = round(float(amount_eur), 2)
    except (TypeError, ValueError):
        amt = 5.0
    if amt < 2.0:
        amt = 2.0

    fee = round(amt * 0.02 + 0.10, 2)
    total = round(amt + fee, 2)
    amount_usdc = round(total * EUR_TO_USDC_RATE, 2)
    onramp_url = build_onramp_card_url(total, amount_usdc, email=email, order_id=order_id)

    return {
        "montant_eur": amt,
        "frais_estimes_eur": fee,
        "total_estime_eur": total,
        "amount_usdc": amount_usdc,
        "usdc_contract_base": BASE_USDC_CONTRACT,
        "chain_id": 8453,
        "chain_hex": "0x2105",
        "network_name": "Base Mainnet",
        "rail": "Direct Coffre Safe (Wallet USDC ou Carte -> USDC On-Ramp)",
        "safe_wallet": SAFE_BASE_WALLET or "Non configuré",
        "safe_wallet_configured": bool(SAFE_BASE_WALLET),
        "alchemy_rpc_configured": bool(ALCHEMY_BASE_RPC),
        "onramp_card_url": onramp_url,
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


def verify_onchain_receipt(tx_hash: str):
    if not tx_hash.startswith("0x") or len(tx_hash) < 10:
        return {"ok": False, "code": 400, "status": "invalid_tx_hash", "error": "Hash de transaction invalide (0x...)"}
    if not ALCHEMY_BASE_RPC:
        return {"ok": False, "code": 400, "status": "pending_config", "error": "ALCHEMY_BASE_RPC manquant sur Render"}

    rpc_resp = requests.post(
        ALCHEMY_BASE_RPC,
        json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_hash]},
        timeout=15,
    )
    if rpc_resp.status_code >= 400:
        return {"ok": False, "code": 502, "status": "rpc_error", "error": rpc_resp.text}

    receipt = (rpc_resp.json() or {}).get("result")
    if not receipt:
        return {"ok": False, "code": 202, "status": "pending_or_not_found", "tx_hash": tx_hash}

    tx_ok = receipt.get("status") == "0x1"
    to_addr = (receipt.get("to") or "").lower()
    expected_safe = SAFE_BASE_WALLET.lower()
    erc20_recipients = _extract_erc20_recipients(receipt.get("logs"))
    matches_native = bool(expected_safe and to_addr == expected_safe)
    matches_erc20 = bool(expected_safe and expected_safe in erc20_recipients)
    matches_safe = matches_native or matches_erc20

    return {
        "ok": True,
        "code": 200,
        "tx_hash": tx_hash,
        "tx_success": tx_ok,
        "to_address": receipt.get("to"),
        "from_address": receipt.get("from"),
        "erc20_recipients": erc20_recipients,
        "matches_native": matches_native,
        "matches_erc20": matches_erc20,
        "matches_safe_wallet": matches_safe,
    }


def build_order_deliverable(order: dict):
    offer = OFFERS_CATALOG.get(order["offer_id"], OFFERS_CATALOG["CUSTOM"])
    deliverable = {
        "order_id": order["order_id"],
        "offre": order["offer_title"],
        "montant_paye_eur": order["total_eur"],
        "montant_paye_usdc": order["amount_usdc"],
        "titre_acces": offer["delivery_title"],
        "instructions": offer["delivery_note"],
        "cle_acces": f"ECO-{order['order_id']}-{order['access_token'][:8].upper()}",
        "lien_portail": f"/api/orders/{order['order_id']}?token={order['access_token']}",
        "delivre_le": datetime.utcnow().isoformat(),
    }
    if groq_client:
        try:
            res = groq_client.chat.completions.create(
                model=MODEL_NAME,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Tu génères le kit de bienvenue personnalisé livré immédiatement après achat d'un pack "
                            "EcoAutomone Agency IA. Réponds en JSON avec les clés : message_bienvenue, "
                            "plan_action_3_etapes, bonus_inclus."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Client: {order['customer_email']} | Offre: {order['offer_title']} ({order['total_eur']} EUR)",
                    },
                ],
                response_format={"type": "json_object"},
                temperature=0.3,
            )
            deliverable["kit_ia_personnalise"] = json.loads(res.choices[0].message.content)
        except Exception:
            pass
    return deliverable


@app.route("/", methods=["GET"])
def index_ui():
    return """<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>EcoAutomone Agency IA — Commander &amp; Payer (Carte -> USDC / Wallet)</title>
  <style>
    body { font-family: Arial, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 14px; }
    .wrap { max-width: 640px; margin: 12px auto; display: flex; flex-direction: column; gap: 14px; }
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
    .amounts { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 8px; margin: 10px 0; }
    .amt-btn { padding: 10px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-weight: bold; cursor: pointer; text-align: left; font-size: 12px; }
    .amt-btn.active { background: #1d4ed8; border-color: #60a5fa; }
    .act-btn { width: 100%; padding: 12px; margin-top: 8px; border: none; border-radius: 10px; font-size: 14px; font-weight: bold; cursor: pointer; }
    .wallet-btn { background: #f59e0b; color: #0f172a; }
    .usdc-btn { background: #7c3aed; color: #ffffff; }
    .card-btn { background: #16a34a; color: #ffffff; }
    .verify-btn { background: #0284c7; color: #ffffff; }
    .orch-btn { background: #0d9488; color: #ffffff; }
    .sec-btn { padding: 9px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-weight: bold; cursor: pointer; font-size: 12px; }
    .row-btns { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
    label { display: block; font-size: 12px; color: #94a3b8; margin-top: 10px; margin-bottom: 4px; }
    input, select { width: 100%; box-sizing: border-box; padding: 10px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 13px; }
    .status-banner { background: #0f172a; border: 1px solid #334155; border-radius: 10px; padding: 10px 12px; font-size: 12px; margin-top: 10px; color: #e2e8f0; }
    .delivery-card { display: none; background: #052e16; border: 1px solid #22c55e; border-radius: 12px; padding: 14px; margin-top: 12px; }
    pre { background: #090d16; border: 1px solid #334155; border-radius: 8px; padding: 12px; font-size: 12px; color: #e2e8f0; white-space: pre-wrap; word-break: break-word; max-height: 280px; overflow-y: auto; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="box">
      <h1>EcoAutomone Agency IA</h1>
      <p>Commande tout montant (dès 2 €) : paie par <strong>Carte bancaire -> USDC</strong> directement vers notre coffre Safe, ou via ton <strong>Portefeuille Web3</strong>.</p>
      <div class="grid-2">
        <div class="pill"><strong>Réseau :</strong> Base Mainnet (Safe)</div>
        <div class="pill"><strong>Encaissement :</strong> 100 % USDC Safe</div>
        <div class="pill"><strong>Montant :</strong> Libre (5 €, 10 € ou sur-mesure)</div>
        <div class="pill"><strong>Livraison :</strong> Automatique après tx</div>
      </div>
    </div>

    <div class="box">
      <h2>1. Commander &amp; Payer (Carte -> USDC Safe ou Wallet)</h2>
      <div class="trust-strip">
        <span class="trust-badge"><span class="dot dot-green"></span>Carte -> USDC Safe</span>
        <span class="trust-badge"><span class="dot dot-amber"></span>MetaMask / Coinbase / Rabby</span>
        <span class="trust-badge"><span class="dot dot-purple"></span>Base USDC</span>
      </div>

      <button type="button" class="act-btn wallet-btn" id="connect-wallet-btn" onclick="connectWallet()">
        Connecter mon portefeuille Web3 (Optionnel si paiement par Carte)
      </button>
      <div class="status-banner" id="wallet-status">
        Portefeuille : <strong>Non connecté</strong> (tu peux soit connecter ton wallet, soit payer directement par carte -> USDC vers le Safe)
      </div>

      <label>Choisis un pack ou saisis ton montant libre (€)</label>
      <div class="amounts">
        <button type="button" class="amt-btn active" id="btn-5" onclick="selectOffer('PACK_5', 5)">
          5 €<br/><small style="color:#93c5fd;">Pack Express</small>
        </button>
        <button type="button" class="amt-btn" id="btn-10" onclick="selectOffer('PACK_10', 10)">
          10 €<br/><small style="color:#93c5fd;">Pack Pro</small>
        </button>
        <button type="button" class="amt-btn" id="btn-custom" onclick="selectOffer('CUSTOM', 25)">
          Sur-mesure<br/><small style="color:#93c5fd;">Montant libre</small>
        </button>
      </div>

      <label for="amount-input">Montant de ta commande en EUR (minimum 2 €)</label>
      <input id="amount-input" type="number" min="2" step="0.5" value="5" oninput="onAmountInputChange()" />

      <label for="customer-email">Ton email de livraison (obligatoire)</label>
      <input id="customer-email" type="email" placeholder="client@exemple.com" required />

      <label for="customer-contact">Telegram / WhatsApp / Besoin précis (optionnel)</label>
      <input id="customer-contact" type="text" placeholder="@tonpseudo ou détail de ta demande" />

      <p id="quote-line">Chargement du devis...</p>

      <button type="button" class="act-btn card-btn" onclick="orderAndPayCardToUsdc()">
        Payer par Carte bancaire -> USDC direct vers Safe (Sans Stripe)
      </button>
      <button type="button" class="act-btn usdc-btn" onclick="orderAndPayWalletUsdc()">
        Payer en 1 clic depuis mon Portefeuille Web3 (USDC Base)
      </button>

      <div class="status-banner" id="active-order-banner" style="display:none;"></div>

      <label for="tx-hash-input">Hash de transaction Base (0x...) — pour débloquer la livraison</label>
      <input id="tx-hash-input" type="text" placeholder="0x..." />
      <button type="button" class="act-btn verify-btn" onclick="confirmOrderPayment()">
        Vérifier le paiement on-chain &amp; Débloquer ma livraison
      </button>

      <div class="delivery-card" id="delivery-card">
        <h2 style="color:#86efac; margin-top:0;">Commande confirmée &amp; livrée !</h2>
        <div id="delivery-details" style="font-size:13px; line-height:1.5;"></div>
      </div>
    </div>

    <div class="box">
      <h2>2. Administration — Pilote Orchestrateur &amp; Commandes</h2>
      <label for="secret-input">Clé secrète administrateur (OWN_WEBHOOK_SECRET)</label>
      <input id="secret-input" type="password" placeholder="Réservé à l'administrateur..." />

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
      <input id="need-input" type="text" value="Action autonome 1 clic carte -> USDC Safe" />

      <button type="button" class="act-btn orch-btn" onclick="runOrchestrator()">
        Lancer l'orchestrateur (/api/webhook/orchestrator)
      </button>

      <div class="row-btns">
        <button type="button" class="sec-btn" onclick="checkHealth()">État (/health)</button>
        <button type="button" class="sec-btn" onclick="loadOrders()">Commandes clients</button>
        <button type="button" class="sec-btn" onclick="loadLogs()">Logs orchestrateur</button>
      </div>
    </div>

    <div class="box">
      <h2>3. Console de suivi</h2>
      <pre id="output-box">Prêt. Choisis un montant, indique ton email et paie par Carte -> USDC ou Wallet.</pre>
    </div>
  </div>

  <script>
    let selectedOfferId = "PACK_5";
    let amountEur = 5;
    let currentQuote = null;
    let connectedWallet = "";
    let currentOrderId = "";
    let currentOrderToken = "";

    async function refreshQuote() {
      const r = await fetch("/api/payments/quote?amount_eur=" + encodeURIComponent(amountEur));
      currentQuote = await r.json();
      document.getElementById("quote-line").innerHTML =
        "Montant : <strong>" + currentQuote.montant_eur.toFixed(2) + " €</strong> | " +
        "Frais estimés : <strong>" + currentQuote.frais_estimes_eur.toFixed(2) + " €</strong> | " +
        "Total : <strong>" + currentQuote.total_estime_eur.toFixed(2) + " €</strong> " +
        "(soit <strong>" + currentQuote.amount_usdc.toFixed(2) + " USDC</strong> sur Base)<br/>" +
        "Coffre Safe destinataire : <code>" + currentQuote.safe_wallet + "</code>";
      return currentQuote;
    }

    async function selectOffer(offerId, val) {
      selectedOfferId = offerId;
      amountEur = val;
      document.getElementById("amount-input").value = val;
      document.getElementById("btn-5").classList.toggle("active", offerId === "PACK_5");
      document.getElementById("btn-10").classList.toggle("active", offerId === "PACK_10");
      document.getElementById("btn-custom").classList.toggle("active", offerId === "CUSTOM");
      await refreshQuote();
    }

    async function onAmountInputChange() {
      const raw = parseFloat(document.getElementById("amount-input").value);
      if (!isNaN(raw) && raw >= 2) {
        amountEur = raw;
        if (raw === 5) selectedOfferId = "PACK_5";
        else if (raw === 10) selectedOfferId = "PACK_10";
        else selectedOfferId = "CUSTOM";
        document.getElementById("btn-5").classList.toggle("active", selectedOfferId === "PACK_5");
        document.getElementById("btn-10").classList.toggle("active", selectedOfferId === "PACK_10");
        document.getElementById("btn-custom").classList.toggle("active", selectedOfferId === "CUSTOM");
        await refreshQuote();
      }
    }

    async function switchToBaseNetwork() {
      if (!window.ethereum) return false;
      try {
        await window.ethereum.request({
          method: "wallet_switchEthereumChain",
          params: [{ chainId: "0x2105" }],
        });
        return true;
      } catch (switchErr) {
        if (switchErr.code === 4902) {
          await window.ethereum.request({
            method: "wallet_addEthereumChain",
            params: [{
              chainId: "0x2105",
              chainName: "Base Mainnet",
              nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
              rpcUrls: ["https://mainnet.base.org"],
              blockExplorerUrls: ["https://basescan.org"]
            }],
          });
          return true;
        }
        throw switchErr;
      }
    }

    async function connectWallet() {
      const statusEl = document.getElementById("wallet-status");
      const btnEl = document.getElementById("connect-wallet-btn");
      if (!window.ethereum) {
        statusEl.innerHTML = "Aucun portefeuille Web3 détecté. Tu peux payer directement par <strong>Carte bancaire -> USDC</strong> ci-dessous, ou ouvrir ce lien dans MetaMask / Coinbase Wallet.";
        return null;
      }
      try {
        const accounts = await window.ethereum.request({ method: "eth_requestAccounts" });
        connectedWallet = (accounts && accounts[0]) ? accounts[0] : "";
        await switchToBaseNetwork();
        const shortAddr = connectedWallet.slice(0, 6) + "..." + connectedWallet.slice(-4);
        statusEl.innerHTML = "Portefeuille connecté (Base Mainnet) : <strong>" + connectedWallet + "</strong>";
        btnEl.textContent = "Portefeuille connecté : " + shortAddr;
        return connectedWallet;
      } catch (err) {
        statusEl.innerHTML = "Connexion interrompue : " + (err.message || err);
        return null;
      }
    }

    async function createOrderRecord(paymentMethod) {
      const email = document.getElementById("customer-email").value.trim();
      const contact = document.getElementById("customer-contact").value.trim();
      const rawAmt = parseFloat(document.getElementById("amount-input").value) || amountEur;
      if (!email || !email.includes("@")) {
        alert("Merci d'indiquer une adresse email valide pour recevoir ta commande.");
        return null;
      }
      if (rawAmt < 2) {
        alert("Le montant minimum est de 2 €.");
        return null;
      }
      const r = await fetch("/api/orders/create", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          offer_id: selectedOfferId,
          custom_amount_eur: rawAmt,
          customer_email: email,
          customer_contact: contact,
          payment_method: paymentMethod,
          wallet_address: connectedWallet
        })
      });
      const data = await r.json();
      if (!r.ok) {
        document.getElementById("output-box").textContent = JSON.stringify(data, null, 2);
        return null;
      }
      currentOrderId = data.order.order_id;
      currentOrderToken = data.order.access_token;
      const banner = document.getElementById("active-order-banner");
      banner.style.display = "block";
      banner.innerHTML = "Commande enregistrée : <strong>" + currentOrderId + "</strong> (" + data.order.offer_title + " — <strong>" + data.order.total_eur.toFixed(2) + " €</strong> / <strong>" + data.order.amount_usdc + " USDC</strong>)";
      return data;
    }

    async function orderAndPayCardToUsdc() {
      const box = document.getElementById("output-box");
      const created = await createOrderRecord("carte_onramp_usdc_safe");
      if (!created) return;

      const onrampUrl = created.payment_instructions.onramp_card_url;
      if (!onrampUrl) {
        box.textContent = "Configure SAFE_BASE_WALLET sur Render pour activer le lien Carte -> USDC vers Safe.";
        return;
      }
      box.textContent = JSON.stringify({
        statut: "Commande créée — ouverture du paiement Carte -> USDC vers le coffre Safe",
        order_id: currentOrderId,
        montant_eur: created.order.total_eur,
        montant_usdc: created.order.amount_usdc,
        destination_safe: created.payment_instructions.safe_wallet,
        etape_suivante: "Finalise le paiement par carte dans la fenêtre ouverte, puis colle le hash Base (0x...) ci-dessous pour débloquer ton accès."
      }, null, 2);
      window.open(onrampUrl, "_blank");
    }

    function encodeErc20TransferData(toAddress, amountUsdc) {
      const cleanTo = toAddress.toLowerCase().replace(/^0x/, "").padStart(64, "0");
      const rawUnits = BigInt(Math.round(Number(amountUsdc) * 1_000_000));
      const hexUnits = rawUnits.toString(16).padStart(64, "0");
      return "0xa9059cbb" + cleanTo + hexUnits;
    }

    async function orderAndPayWalletUsdc() {
      const box = document.getElementById("output-box");
      if (!connectedWallet) {
        await connectWallet();
      }
      const created = await createOrderRecord("wallet_usdc_safe");
      if (!created) return;

      const safeWallet = created.payment_instructions.safe_wallet;
      const usdcContract = created.payment_instructions.usdc_contract_base;
      const amountUsdc = created.order.amount_usdc;

      if (!safeWallet || !safeWallet.startsWith("0x")) {
        box.textContent = "Configuration Safe en attente côté serveur (SAFE_BASE_WALLET manquant).";
        return;
      }

      if (!window.ethereum || !connectedWallet) {
        box.textContent = JSON.stringify({
          message: "Commande créée. Envoie le montant en USDC (Base) vers safe_wallet puis colle le tx_hash ci-dessous.",
          order_id: currentOrderId,
          safe_wallet: safeWallet,
          amount_usdc: amountUsdc,
          network: "Base Mainnet"
        }, null, 2);
        return;
      }

      try {
        box.textContent = "Signature wallet pour envoyer " + amountUsdc + " USDC vers le coffre Safe...";
        await switchToBaseNetwork();
        const dataHex = encodeErc20TransferData(safeWallet, amountUsdc);
        const txHash = await window.ethereum.request({
          method: "eth_sendTransaction",
          params: [{
            from: connectedWallet,
            to: usdcContract,
            data: dataHex
          }]
        });
        document.getElementById("tx-hash-input").value = txHash;
        box.textContent = "Transaction envoyée (" + txHash + "). Vérification automatique en cours...";
        setTimeout(() => confirmOrderPayment(), 4000);
      } catch (err) {
        box.textContent = "Transaction annulée ou erreur wallet : " + (err.message || err);
      }
    }

    async function confirmOrderPayment() {
      const box = document.getElementById("output-box");
      const txHash = document.getElementById("tx-hash-input").value.trim();
      if (!txHash) {
        alert("Colle d'abord le hash de transaction Base (0x...).");
        return;
      }
      box.textContent = "Vérification on-chain Base en cours...";
      const r = await fetch("/api/orders/confirm-payment", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          order_id: currentOrderId,
          token: currentOrderToken,
          tx_hash: txHash,
          wallet_address: connectedWallet
        })
      });
      const data = await r.json();
      box.textContent = JSON.stringify(data, null, 2);

      if (data.status === "PAYEE_ET_LIVREE" && data.deliverable) {
        const card = document.getElementById("delivery-card");
        const details = document.getElementById("delivery-details");
        card.style.display = "block";
        details.innerHTML =
          "<strong>Commande :</strong> " + data.order_id + "<br/>" +
          "<strong>Offre :</strong> " + data.deliverable.titre_acces + "<br/>" +
          "<strong>Clé d'accès :</strong> <code>" + data.deliverable.cle_acces + "</code><br/>" +
          "<strong>Détails :</strong> " + data.deliverable.instructions;
      }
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
      const r = await fetch("/api/webhook/orchestrator", {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify(payload)
      });
      box.textContent = "HTTP " + r.status + "\\n" + await r.text();
    }

    async function checkHealth() {
      const r = await fetch("/health");
      document.getElementById("output-box").textContent = "HTTP " + r.status + "\\n" + await r.text();
    }

    async function loadOrders() {
      const r = await fetch("/api/orders/admin/list", { headers: getAuthHeaders() });
      document.getElementById("output-box").textContent = "HTTP " + r.status + "\\n" + await r.text();
    }

    async function loadLogs() {
      const r = await fetch("/api/orchestrator/logs", { headers: getAuthHeaders() });
      document.getElementById("output-box").textContent = "HTTP " + r.status + "\\n" + await r.text();
    }

    refreshQuote();
  </script>
</body>
</html>""", 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/api/payments/quote", methods=["GET"])
def api_payments_quote():
    amount_eur = request.args.get("amount_eur", "5")
    return jsonify(compute_direct_safe_quote(amount_eur)), 200


@app.route("/api/orders/create", methods=["POST"])
def api_orders_create():
    data = request.get_json(force=True, silent=True) or {}
    email = (data.get("customer_email") or "").strip()
    if not email or "@" not in email:
        return jsonify({"error": "Adresse email invalide"}), 400

    offer_id = (data.get("offer_id") or "CUSTOM").strip()
    offer = OFFERS_CATALOG.get(offer_id, OFFERS_CATALOG["CUSTOM"])
    requested_amt = data.get("custom_amount_eur") or offer["default_price_eur"]

    now = datetime.utcnow().isoformat()
    order_id = f"CMD-{int(time.time())}-{secrets.token_hex(2).upper()}"
    access_token = secrets.token_hex(16)
    quote = compute_direct_safe_quote(requested_amt, email=email, order_id=order_id)

    offer_title = offer["title"] if offer_id in ("PACK_5", "PACK_10") else f"Commande sur-mesure ({quote['montant_eur']:.2f} €)"

    order = {
        "order_id": order_id,
        "customer_email": email,
        "customer_contact": (data.get("customer_contact") or "").strip(),
        "offer_id": offer["id"],
        "offer_title": offer_title,
        "amount_eur": quote["montant_eur"],
        "total_eur": quote["total_estime_eur"],
        "amount_usdc": quote["amount_usdc"],
        "payment_method": (data.get("payment_method") or "carte_onramp_usdc_safe").strip(),
        "wallet_address": (data.get("wallet_address") or "").strip(),
        "tx_hash": "",
        "status": "EN_ATTENTE_PAIEMENT",
        "access_token": access_token,
        "deliverable": {},
        "created_at": now,
        "updated_at": now,
    }
    db_create_order(order)

    notify_telegram(
        f"[NOUVELLE COMMANDE {order_id}]\n"
        f"Client: {email} ({order['customer_contact'] or 'sans contact'})\n"
        f"Offre: {offer_title} | {quote['total_estime_eur']} EUR ({quote['amount_usdc']} USDC)\n"
        f"Mode: {order['payment_method']} | Statut: EN_ATTENTE_PAIEMENT"
    )

    return jsonify({
        "status": "created",
        "order": {
            "order_id": order_id,
            "offer_id": offer["id"],
            "offer_title": offer_title,
            "total_eur": quote["total_estime_eur"],
            "amount_usdc": quote["amount_usdc"],
            "status": order["status"],
            "access_token": access_token,
        },
        "payment_instructions": {
            "safe_wallet": SAFE_BASE_WALLET,
            "usdc_contract_base": BASE_USDC_CONTRACT,
            "chain_id": 8453,
            "onramp_card_url": quote["onramp_card_url"],
        },
    }), 201


@app.route("/api/orders/confirm-payment", methods=["POST"])
def api_orders_confirm_payment():
    data = request.get_json(force=True, silent=True) or {}
    order_id = (data.get("order_id") or "").strip()
    token = (data.get("token") or "").strip()
    tx_hash = (data.get("tx_hash") or "").strip()
    wallet_addr = (data.get("wallet_address") or "").strip()

    check = verify_onchain_receipt(tx_hash)
    if not check.get("ok"):
        return jsonify(check), check.get("code", 400)

    if not check.get("tx_success"):
        return jsonify({"status": "tx_failed_onchain", "detail": check}), 400

    if not check.get("matches_safe_wallet"):
        return jsonify({
            "status": "wrong_recipient",
            "error": "La transaction on-chain n'a pas été envoyée vers le coffre Safe configuré.",
            "detail": check,
        }), 400

    order = db_get_order(order_id) if order_id else None
    if order and token and not hmac.compare_digest(token, order["access_token"]):
        return jsonify({"error": "Token de commande invalide"}), 403

    if order:
        deliverable = order.get("deliverable") or build_order_deliverable(order)
        db_mark_order_paid(order["order_id"], tx_hash, wallet_addr or check.get("from_address", ""), deliverable)
        notify_telegram(
            f"[COMMANDE PAYÉE & LIVRÉE ✅ {order['order_id']}]\n"
            f"Client: {order['customer_email']} | Offre: {order['offer_title']}\n"
            f"Montant: {order['total_eur']} EUR ({order['amount_usdc']} USDC)\n"
            f"TX: {tx_hash}\n"
            f"Clé livrée: {deliverable.get('cle_acces')}"
        )
        return jsonify({
            "status": "PAYEE_ET_LIVREE",
            "order_id": order["order_id"],
            "tx_hash": tx_hash,
            "deliverable": deliverable,
        }), 200

    record_payment({"rail": "direct_safe", "tx_hash": tx_hash, "onchain": check, "ts": datetime.utcnow().isoformat()})
    notify_telegram(f"[PAIEMENT SAFE VÉRIFIÉ ✅] TX {tx_hash} | Vers Safe: True")
    return jsonify({"status": "VERIFIED_NO_ORDER_ID", "tx_hash": tx_hash, "onchain": check}), 200


@app.route("/api/orders/<order_id>", methods=["GET"])
def api_get_order_status(order_id: str):
    token = (request.args.get("token") or "").strip()
    order = db_get_order(order_id)
    if not order:
        return jsonify({"error": "Commande introuvable"}), 404
    if not token or not hmac.compare_digest(token, order["access_token"]):
        return jsonify({"error": "Accès non autorisé"}), 403
    return jsonify(order), 200


@app.route("/api/orders/admin/list", methods=["GET"])
def api_admin_list_orders():
    if not verify_secret(request):
        return jsonify({"error": "Unauthorized"}), 401
    orders = db_list_orders(30)
    return jsonify({"count": len(orders), "orders": orders}), 200


@app.route("/api/payments/safe/intent", methods=["POST"])
def api_payments_safe_intent():
    data = request.get_json(force=True, silent=True) or {}
    quote = compute_direct_safe_quote(data.get("amount_eur", 5))
    if not SAFE_BASE_WALLET:
        return jsonify({"status": "pending_config", "reason": "SAFE_BASE_WALLET non configuré", "quote": quote}), 200
    return jsonify({
        "status": "ready",
        "intent_id": f"safe_{int(time.time())}",
        "network": "base",
        "safe_wallet": SAFE_BASE_WALLET,
        "quote": quote,
    }), 200


@app.route("/api/payments/safe/verify", methods=["POST"])
def api_payments_safe_verify():
    data = request.get_json(force=True, silent=True) or {}
    tx_hash = (data.get("tx_hash") or "").strip()
    quote = compute_direct_safe_quote(data.get("amount_eur", 5))
    check = verify_onchain_receipt(tx_hash)
    if not check.get("ok"):
        return jsonify(check), check.get("code", 400)
    record = {**check, "quote": quote, "ts": datetime.utcnow().isoformat()}
    record_payment(record)
    if check.get("tx_success"):
        notify_telegram(f"[SAFE VÉRIFIÉ] TX {tx_hash[:14]}... | Vers Safe: {check.get('matches_safe_wallet')}")
    return jsonify(record), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "online",
        "service": "ecoautomone-agency-ia",
        "checkout_ready": True,
        "flexible_amount_ready": True,
        "onramp_card_to_usdc_ready": bool(SAFE_BASE_WALLET),
        "web3_wallet_connect_ready": True,
        "groq_ready": bool(groq_client),
        "secret_ready": bool(ORCHESTRATOR_API_KEY or OWN_WEBHOOK_SECRET),
        "safe_wallet_ready": bool(SAFE_BASE_WALLET),
        "alchemy_rpc_ready": bool(ALCHEMY_BASE_RPC),
        "scheduler_active": HAS_APSCHEDULER,
        "social_accounts": list(SOCIAL_ACCOUNTS.keys()),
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
        social_system_rule = " Ajoute aussi la clé JSON 'post_social' (texte prêt à publier, clair et sans promesse de gain garanti)."
        social_user_context = f" | Réseau cible : {platform_key} ({social_info['handle']} — {social_info['url']}) | Format : {social_info['format']}"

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


if __name__ == "__main__":@app.route("/api/webhook/alchemy", methods=["POST"])
def api_webhook_alchemy():
    secret = (request.args.get("secret") or request.headers.get("X-Webhook-Secret") or "").strip()
    expected = (os.getenv("OWN_WEBHOOK_SECRET") or os.getenv("ORCHESTRATOR_API_KEY") or "").strip()
    if not expected or secret != expected:
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    activities = (payload.get("event") or {}).get("activity") or []
    safe_addr = (os.getenv("SAFE_BASE_WALLET") or SAFE_BASE_WALLET or "").lower()

    matched = []
    for act in activities:
        to_addr = (act.get("toAddress") or "").lower()
        tx_hash = (act.get("hash") or "").strip()
        if tx_hash and safe_addr and to_addr == safe_addr:
            matched.append({
                "hash": tx_hash,
                "asset": act.get("asset") or "TOKEN",
                "value": act.get("value") or 0,
                "from": act.get("fromAddress") or "",
            })

    if not matched:
        return jsonify({"ok": True, "ignored": True, "reason": "no_matching_safe_transfer"}), 200

    tx = matched[0]
    tx_hash = tx["hash"]
    tg_send = globals().get("notify_telegram") or globals().get("send_telegram_message")

    try:
        conn = get_db()
        row = conn.execute(
            "SELECT order_id, customer_email, offer_title, amount_eur FROM orders WHERE status = 'EN_ATTENTE_PAIEMENT' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    except Exception:
        conn, row = None, None

    if row and conn:
        conn.execute(
            "UPDATE orders SET status = 'PAYEE_ET_LIVREE', tx_hash = ?, updated_at = datetime('now') WHERE order_id = ?",
            (tx_hash, row["order_id"]),
        )
        conn.commit()
        if callable(tg_send):
            tg_send(
                f"[PAIEMENT REÇU EN DIRECT - ALCHEMY]\n"
                f"Commande : {row['order_id']} ({row['offer_title']})\n"
                f"Reçu : {tx['value']} {tx['asset']}\n"
                f"Tx Hash : {tx_hash}\n"
                f"Statut : PAYEE_ET_LIVREE"
            )
        return jsonify({"ok": True, "order_id": row["order_id"], "status": "PAYEE_ET_LIVREE", "tx": tx}), 200

    if callable(tg_send):
        tg_send(
            f"[TRANSFERT SAFE DÉTECTÉ - ALCHEMY]\n"
            f"Reçu : {tx['value']} {tx['asset']}\n"
            f"De : {tx['from']}\n"
            f"Tx Hash : {tx_hash}\n"
            f"(Aucune commande EN_ATTENTE_PAIEMENT en cours)"
        )
    return jsonify({"ok": True, "status": "detected_no_pending_order", "tx": tx}), 200

    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
