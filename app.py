from datetime import datetime
import os
import sqlite3
import time
from flask import Flask, jsonify, request
import requests

app = Flask(__name__)

SAFE_BASE_WALLET = os.getenv("SAFE_BASE_WALLET", "0x0671C78D4D9905c680888D480B2bba24FFe45f76")
ALCHEMY_BASE_RPC = os.getenv("ALCHEMY_BASE_RPC", "")
ORCHESTRATOR_API_KEY = os.getenv("ORCHESTRATOR_API_KEY", "")
OWN_WEBHOOK_SECRET = os.getenv("OWN_WEBHOOK_SECRET", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_ADMIN_ID = os.getenv("TELEGRAM_ADMIN_ID", "")
ORDERS_DB_PATH = os.getenv("ORDERS_DB_PATH", "/tmp/ecoautomone_orders.db")

ERC20_TRANSFER_TOPIC0 = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _get_secret() -> str:
    return (ORCHESTRATOR_API_KEY or OWN_WEBHOOK_SECRET or "").strip()


def _extract_provided_secret() -> str:
    auth_header = request.headers.get("Authorization", "")
    bearer = auth_header.replace("Bearer ", "", 1).strip() if auth_header.startswith("Bearer ") else ""
    return (
        bearer
        or request.headers.get("X-Webhook-Secret", "")
        or request.args.get("secret", "")
        or request.args.get("api_key", "")
    ).strip()


def get_db():
    conn = sqlite3.connect(ORDERS_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT UNIQUE,
            customer_email TEXT,
            offer_title TEXT,
            amount_eur REAL,
            status TEXT DEFAULT 'EN_ATTENTE_PAIEMENT',
            tx_hash TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.commit()
    return conn


def notify_telegram(message: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_ADMIN_ID:
        return False
    try:
        res = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_ADMIN_ID, "text": message},
            timeout=10,
        )
        return res.status_code == 200
    except Exception:
        return False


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
def index():
    return jsonify({
        "service": "ecoautomone-agency-ia-pro",
        "status": "online",
        "safe_wallet": SAFE_BASE_WALLET,
        "endpoints": [
            "/health",
            "/api/payments/safe/verify",
            "/api/webhook/orchestrator",
            "/api/webhook/alchemy",
        ],
    }), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "ok": True,
        "safe_wallet_ready": bool(SAFE_BASE_WALLET),
        "alchemy_rpc_ready": bool(ALCHEMY_BASE_RPC),
        "orchestrator_key_ready": bool(_get_secret()),
        "telegram_ready": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_ADMIN_ID),
        "ts": datetime.utcnow().isoformat(),
    }), 200


@app.route("/api/payments/safe/verify", methods=["POST"])
def api_payments_safe_verify():
    data = request.get_json(force=True, silent=True) or {}
    tx_hash = (data.get("tx_hash") or "").strip()
    if not tx_hash.startswith("0x") or len(tx_hash) < 10:
        return jsonify({"ok": False, "status": "invalid_tx_hash", "error": "Hash invalide (0x...)"}), 400
    if not ALCHEMY_BASE_RPC:
        return jsonify({"ok": False, "status": "pending_config", "error": "ALCHEMY_BASE_RPC manquant"}), 400

    rpc_resp = requests.post(
        ALCHEMY_BASE_RPC,
        json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_hash]},
        timeout=20,
    )
    if rpc_resp.status_code >= 400:
        return jsonify({"ok": False, "status": "rpc_error", "detail": rpc_resp.text}), 502

    receipt = (rpc_resp.json() or {}).get("result")
    if not receipt:
        return jsonify({"ok": False, "status": "pending_or_not_found", "tx_hash": tx_hash}), 202

    tx_ok = receipt.get("status") == "0x1"
    to_addr = (receipt.get("to") or "").lower()
    expected_safe = SAFE_BASE_WALLET.lower()
    erc20_recipients = _extract_erc20_recipients(receipt.get("logs"))
    matches_native = bool(expected_safe and to_addr == expected_safe)
    matches_erc20 = bool(expected_safe and expected_safe in erc20_recipients)
    matches_safe = matches_native or matches_erc20

    record = {
        "ok": True,
        "tx_hash": tx_hash,
        "tx_success": tx_ok,
        "to_address": receipt.get("to"),
        "matches_native": matches_native,
        "matches_erc20": matches_erc20,
        "matches_safe_wallet": matches_safe,
        "ts": datetime.utcnow().isoformat(),
    }
    if tx_ok and matches_safe:
        notify_telegram(f"[SAFE VÉRIFIÉ] TX {tx_hash} | Vers Safe: True")
    return jsonify(record), 200


@app.route("/api/webhook/orchestrator", methods=["POST"])
def api_webhook_orchestrator():
    expected = _get_secret()
    provided = _extract_provided_secret()
    if not expected or provided != expected:
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    run_id = f"orch_{int(time.time())}"
    notify_telegram(f"[ORCHESTRATEUR {run_id}] Déclenché en direct : {payload}")
    return jsonify({"ok": True, "run_id": run_id, "status": "accepted"}), 202


@app.route("/api/webhook/alchemy", methods=["POST"])
def api_webhook_alchemy():
    expected = _get_secret()
    provided = _extract_provided_secret()
    if not expected or provided != expected:
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    activities = (payload.get("event") or {}).get("activity") or []
    safe_addr = (os.getenv("SAFE_BASE_WALLET") or SAFE_BASE_WALLET or "").strip().lower()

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
        return jsonify({"ok": True, "ignored": True, "reason": "no_matching_safe_transfer"}), 200

    tx = matched[0]
    tx_hash = tx["hash"]
    conn = get_db()
    row = conn.execute(
        "SELECT order_id, customer_email, offer_title, amount_eur FROM orders WHERE status = 'EN_ATTENTE_PAIEMENT' ORDER BY created_at DESC LIMIT 1"
    ).fetchone()

    if row:
        conn.execute(
            "UPDATE orders SET status = 'PAYEE_ET_LIVREE', tx_hash = ?, updated_at = datetime('now') WHERE order_id = ?",
            (tx_hash, row["order_id"]),
        )
        conn.commit()
        notify_telegram(
            f"[PAIEMENT REÇU EN DIRECT - ALCHEMY]\n"
            f"Commande : {row['order_id']} ({row['offer_title']})\n"
            f"Reçu : {tx['value']} {tx['asset']}\n"
            f"Tx Hash : {tx_hash}\n"
            f"Statut : PAYEE_ET_LIVREE"
        )
        return jsonify({"ok": True, "order_id": row["order_id"], "status": "PAYEE_ET_LIVREE", "tx": tx}), 200

    notify_telegram(
        f"[TRANSFERT SAFE DÉTECTÉ - ALCHEMY]\n"
        f"Reçu : {tx['value']} {tx['asset']}\n"
        f"De : {tx['from']}\n"
        f"Tx Hash : {tx_hash}\n"
        f"(Aucune commande EN_ATTENTE_PAIEMENT en cours)"
    )
    return jsonify({"ok": True, "status": "detected_no_pending_order", "tx": tx}), 200


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
