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


def record_log(entry: dict) -> None:
    with _rate_lock:
        _execution_logs.append(entry)
        if len(_execution_logs) > 100:
            _execution_logs.pop(0)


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


@app.route("/", methods=["GET"])
def index_ui():
    return """<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>EcoAutomone Agency IA — Paiement 1 Clic</title>
  <style>
    body { font-family: Arial, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 20px; }
    .box { max-width: 460px; margin: 24px auto; background: #1e293b; border: 1px solid #334155; border-radius: 14px; padding: 22px; }
    h1 { font-size: 20px; margin: 0 0 8px; }
    p { color: #cbd5e1; font-size: 14px; line-height: 1.5; }
    .amounts { display: flex; gap: 10px; margin: 14px 0; }
    .amt-btn { flex: 1; padding: 10px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-weight: bold; cursor: pointer; }
    .amt-btn.active { background: #2563eb; border-color: #3b82f6; }
    .pay-btn { width: 100%; padding: 13px; margin-top: 10px; border: none; border-radius: 10px; font-size: 15px; font-weight: bold; cursor: pointer; }
    .card-btn { background: #16a34a; color: #ffffff; }
    .crypto-btn { background: #7c3aed; color: #ffffff; }
    .status { margin-top: 16px; padding: 12px; border-radius: 8px; background: #0f172a; border: 1px solid #334155; font-size: 13px; color: #e2e8f0; }
  </style>
</head>
<body>
  <div class="box">
    <h1>EcoAutomone Agency IA</h1>
    <p>Paiement en 1 clic — Carte bancaire (Stripe) &amp; portefeuilles crypto (Safe).</p>

    <div class="amounts">
      <button type="button" class="amt-btn active" id="btn-5" onclick="selectAmount(5)">Test 5 €</button>
      <button type="button" class="amt-btn" id="btn-10" onclick="selectAmount(10)">Test 10 €</button>
    </div>
    <p>Montant choisi : <strong id="selected-amount">5 €</strong> (frais transparents affichés avant validation)</p>

    <button type="button" class="pay-btn card-btn" onclick="triggerFlow('Carte (Stripe)')">
      Payer en 1 clic par Carte (Stripe)
    </button>
    <button type="button" class="pay-btn crypto-btn" onclick="triggerFlow('Portefeuilles Crypto (Safe)')">
      Payer en 1 clic Crypto (Tous portefeuilles / Safe)
    </button>

    <div class="status" id="ui-status">Interface active sur Render. Sélectionnez un montant et un mode de paiement.</div>
  </div>

  <script>
    let currentEur = 5;
    function selectAmount(val) {
      currentEur = val;
      document.getElementById("selected-amount").textContent = val + " €";
      document.getElementById("btn-5").classList.toggle("active", val === 5);
      document.getElementById("btn-10").classList.toggle("active", val === 10);
    }
    function triggerFlow(mode) {
      document.getElementById("ui-status").textContent =
        "Mode sélectionné : " + mode + " — Montant : " + currentEur + " €. Prêt pour le branchement Stripe / WalletConnect + Safe.";
    }
  </script>
</body>
</html>""", 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "online",
        "service": "ecoautomone-agency-ia",
        "groq_ready": bool(groq_client),
        "secret_ready": bool(ORCHESTRATOR_API_KEY or OWN_WEBHOOK_SECRET),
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
