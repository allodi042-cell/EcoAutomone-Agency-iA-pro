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

app = Flask(__name__)

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
OWN_WEBHOOK_SECRET = os.getenv("OWN_WEBHOOK_SECRET", "").strip()
SAFE_BASE_WALLET = os.getenv("SAFE_BASE_WALLET", "").strip()
ALCHEMY_BASE_RPC = os.getenv("ALCHEMY_BASE_RPC", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_ID = os.getenv("TELEGRAM_ADMIN_ID", "").strip()

MIN_MARGIN_PCT = float(os.getenv("MIN_MARGIN_PCT", "35.0"))
MAX_REQS_PER_MINUTE = int(os.getenv("MAX_REQS_PER_MINUTE", "30"))
DEDUP_COOLDOWN_SEC = int(os.getenv("DEDUP_COOLDOWN_SEC", "30"))

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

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

_rate_lock = threading.Lock()
_req_timestamps = []
_recent_dedup = {}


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


def verify_secret(req) -> bool:
  if not OWN_WEBHOOK_SECRET:
    return False
  provided = req.headers.get("X-Webhook-Secret") or req.args.get("secret") or ""
  return hmac.compare_digest(provided.strip(), OWN_WEBHOOK_SECRET)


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


@app.route("/health", methods=["GET"])
def health():
  return jsonify({
      "status": "online",
      "service": "ecoautomone-agency-ia",
      "groq_ready": bool(groq_client),
      "secret_ready": bool(OWN_WEBHOOK_SECRET),
      "alchemy_ready": bool(ALCHEMY_BASE_RPC),
      "min_margin_pct": MIN_MARGIN_PCT,
      "timestamp": datetime.utcnow().isoformat(),
  })


def run_isolated_pole(pole_name: str, payload: dict):
  cfg = POLE_CONFIG[pole_name]
  need = payload.get("need") or payload.get("offre") or "Action autonome standard"
  price_eur = payload.get("prix_eur", 97 if pole_name == "CASHFLOW_RAPIDE" else 290)
  cost_eur = payload.get("cout_eur", 15 if pole_name == "CASHFLOW_RAPIDE" else 55)
  discount_pct = payload.get("remise_pct", 15)

  dedup_raw = f"{pole_name}:{need}:{price_eur}:{discount_pct}"
  dedup_key = hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()
  allowed, overload_msg = check_anti_overload(dedup_key)
  if not allowed:
    return {"status": "throttled", "pole": pole_name, "reason": overload_msg}

  promo_info = compute_profitable_promo(price_eur, cost_eur, discount_pct)

  if groq_client:
    res = groq_client.chat.completions.create(
        model="llama-3.3-70b-versatile",
        messages=[
            {
                "role": "system",
                "content": (
                    f"Tu opères EXCLUSIVEMENT sur '{pole_name}' (feuille cible : {cfg['sheet']}). "
                    f"{cfg['role']} Sélectionne au maximum {cfg['max_agents_per_run']} agents ciblés. "
                    "Réponds en JSON avec les clés : agents_selectionnes, offre_ou_action, "
                    "strategie_active, securite_statut, livrable."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Besoin : {need} | Promo calculée : {json.dumps(promo_info, ensure_ascii=False)} "
                    f"| Coffre Safe : {SAFE_BASE_WALLET}"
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

  notify_telegram(
      f"[{pole_name} -> {cfg['sheet']}] Prix final: {promo_info['prix_final_eur']} EUR "
      f"(marge {promo_info['marge_estimee_pct']}%) | {result.get('offre_ou_action')}"
  )
  return result


@app.route("/webhook/cashflow-rapide", methods=["POST"])
def webhook_cashflow():
  if not verify_secret(request):
    return jsonify({"error": "Unauthorized"}), 401
  data = request.get_json(force=True) or {}
  return jsonify(run_isolated_pole("CASHFLOW_RAPIDE", data))


@app.route("/webhook/eco-b2b", methods=["POST"])
def webhook_b2b():
  if not verify_secret(request):
    return jsonify({"error": "Unauthorized"}), 401
  data = request.get_json(force=True) or {}
  return jsonify(run_isolated_pole("ECOSYSTEM_B2B", data))


@app.route("/webhook/ecom-auto", methods=["POST"])
def webhook_ecom():
  if not verify_secret(request):
    return jsonify({"error": "Unauthorized"}), 401
  data = request.get_json(force=True) or {}
  return jsonify(run_isolated_pole("ECOMMERCE_AUTO", data))


@app.route("/Execute", methods=["POST"])
def execute_make_router():
  if not verify_secret(request):
    return jsonify({"error": "Unauthorized"}), 401
  data = request.get_json(force=True) or {}
  pole = data.get("pole", "CASHFLOW_RAPIDE")
  if pole not in POLE_CONFIG:
    pole = "CASHFLOW_RAPIDE"
  return jsonify(run_isolated_pole(pole, data))


if __name__ == "__main__":
  app.run(host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
