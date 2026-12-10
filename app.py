import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from flask import Flask, jsonify, request
from groq import Groq
import requests

app = Flask(__name__)

# ==========================================
# 1. CONFIGURATION & SECURITE (VARIABLES ENV)
# ==========================================
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()

OWN_WEBHOOK_SECRET = os.getenv("OWN_WEBHOOK_SECRET", "").strip()
ORCHESTRATOR_API_KEY = os.getenv("ORCHESTRATOR_API_KEY", "").strip()

SAFE_BASE_WALLET = os.getenv(
    "SAFE_BASE_WALLET", "0x0671C78D4D9905c680888D480B2bba24FFe45f76"
).strip()
ALCHEMY_BASE_RPC = os.getenv("ALCHEMY_BASE_RPC", "").strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_ID = os.getenv("TELEGRAM_ADMIN_ID", "").strip()

MIN_MARGIN_PCT = float(os.getenv("MIN_MARGIN_PCT", "35.0"))
MAX_REQS_PER_MINUTE = int(os.getenv("MAX_REQS_PER_MINUTE", "30"))
DEDUP_COOLDOWN_SEC = int(os.getenv("DEDUP_COOLDOWN_SEC", "30"))
DB_PATH = os.getenv("ORDERS_DB_PATH", "/tmp/ecoautomone_orders.db").strip()

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

POLE_CONFIG = {
    "CASHFLOW_RAPIDE": {
        "sheet": "CASHFLOW_16_AGENTS",
        "max_agents_per_run": 2,
        "role": (
            "Couloir Cash-Flow Rapide (16 agents) : micro-offres express,"
            " promos/réductions rentables, rotation tendances sur Base Mainnet"
            " vers coffre Safe."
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
_orch_logs = []


def get_expected_secret() -> str:
  return (OWN_WEBHOOK_SECRET or ORCHESTRATOR_API_KEY or "").strip()


def verify_secret(req) -> bool:
  expected = get_expected_secret()
  if not expected:
    return False

  auth_header = (req.headers.get("Authorization") or "").strip()
  bearer_token = ""
  if auth_header.lower().startswith("bearer "):
    bearer_token = auth_header[7:].strip()

  provided = (
      req.headers.get("X-Webhook-Secret")
      or req.headers.get("x-api-key")
      or req.args.get("secret")
      or bearer_token
      or ""
  ).strip()

  return bool(provided) and hmac.compare_digest(provided, expected)


def notify_telegram(msg: str) -> bool:
  if not TELEGRAM_BOT_TOKEN or not TELEGRAM_ADMIN_ID:
    return False
  try:
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_ADMIN_ID, "text": msg[:4000]},
        timeout=6,
    )
    return r.status_code == 200
  except Exception:
    return False


# ==========================================
# 2. BASE DE DONNEES COMMANDES (SQLITE)
# ==========================================
def get_db():
  conn = sqlite3.connect(DB_PATH, check_same_thread=False)
  conn.row_factory = sqlite3.Row
  conn.execute("""
      CREATE TABLE IF NOT EXISTS orders (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          order_id TEXT UNIQUE NOT NULL,
          customer_email TEXT NOT NULL,
          offer_title TEXT NOT NULL,
          amount_eur REAL NOT NULL,
          status TEXT NOT NULL DEFAULT 'EN_ATTENTE_PAIEMENT',
          tx_hash TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
      )
      """)
  conn.commit()
  return conn


# ==========================================
# 3. LOGIQUE METIER, PROMOS & ANTI-SURCHARGE
# ==========================================
def check_anti_overload(dedup_key: str):
  now = time.time()
  with _rate_lock:
    global _req_timestamps
    _req_timestamps = [t for t in _req_timestamps if now - t < 60]
    if len(_req_timestamps) >= MAX_REQS_PER_MINUTE:
      return False, "Limite de requêtes par minute atteinte"
    _req_timestamps.append(now)

    expired = [
        k for k, ts in _recent_dedup.items() if now - ts > DEDUP_COOLDOWN_SEC
    ]
    for k in expired:
      del _recent_dedup[k]

    if dedup_key in _recent_dedup:
      return False, "Requête identique déjà traitée récemment"
    _recent_dedup[dedup_key] = now

  return True, "OK"


def compute_profitable_promo(
    price_eur: float, cost_eur: float, requested_discount_pct: float
):
  price_eur = max(float(price_eur), 1.0)
  cost_eur = max(float(cost_eur), 0.0)
  requested_discount_pct = max(0.0, min(float(requested_discount_pct), 80.0))

  min_allowed_price = cost_eur / max(0.05, (1.0 - MIN_MARGIN_PCT / 100.0))
  max_discount_allowed_pct = max(
      0.0, (1.0 - min_allowed_price / price_eur) * 100.0
  )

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
  actual_margin_pct = (
      round(((final_price - cost_eur) / final_price) * 100.0, 1)
      if final_price > 0
      else 0.0
  )

  return {
      "prix_initial_eur": round(price_eur, 2),
      "remise_appliquee_pct": final_discount,
      "prix_final_eur": final_price,
      "marge_estimee_pct": actual_margin_pct,
      "marge_plancher_pct": MIN_MARGIN_PCT,
      "mode_promo": promo_mode,
      "bonus_ajoute": bonus_offer,
  }


def build_cashflow_rapide_prompts(
    need: str, promo_info: dict, safe_wallet: str
):
  system_prompt = (
      "Tu es le moteur d'exécution autonome CASHFLOW_RAPIDE d'EcoAutomone"
      " Agency IA. Tu ne fais AUCUN audit, AUCUNE vérification de texte, AUCUNE"
      " introduction polie ('Bonjour !', 'Pour procéder...') et AUCUNE"
      " demande de copier-coller. À partir de chaque demande, tu produis"
      " immédiatement une micro-offre express rentable et prête à être"
      " déployée. Réponds UNIQUEMENT en JSON valide avec exactement ces clés :"
      " 'offre' (objet avec 'titre', 'prix_eur', 'marge_estimee_pct',"
      " 'promesse_express'), 'message_telegram' (chaîne courte prête à"
      " publier avec appel à l'action et adresse Safe si pertinent),"
      " 'plan_action' (liste de 3 actions concrètes et immédiates)."
  )
  user_prompt = (
      f"Mission CASHFLOW_RAPIDE : {need}\n"
      f"Paramètres tarifaires : {json.dumps(promo_info, ensure_ascii=False)}\n"
      f"Coffre Safe (Base Mainnet) : {safe_wallet}"
  )
  return system_prompt, user_prompt


def run_cashflow_rapide_ai(need: str, promo_info: dict, safe_wallet: str):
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
    raw_content = res.choices[0].message.content or "{}"
    parsed = json.loads(raw_content)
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


def run_isolated_pole(pole_name: str, payload: dict):
  pole_key = (
      pole_name if pole_name in POLE_CONFIG else "CASHFLOW_RAPIDE"
  )
  cfg = POLE_CONFIG[pole_key]
  need = (
      payload.get("need")
      or payload.get("offre")
      or "Micro-offre express rentable sur Base Mainnet"
  )
  price_eur = payload.get(
      "prix_eur", 97 if pole_key == "CASHFLOW_RAPIDE" else 290
  )
  cost_eur = payload.get(
      "cout_eur", 15 if pole_key == "CASHFLOW_RAPIDE" else 55
  )
  discount_pct = payload.get("remise_pct", 15)

  dedup_raw = f"{pole_key}:{need}:{price_eur}:{discount_pct}"
  dedup_key = hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()
  allowed, overload_msg = check_anti_overload(dedup_key)
  if not allowed:
    return {
        "ok": False,
        "status": "throttled",
        "agent": pole_key,
        "pole": pole_key,
        "reason": overload_msg,
    }

  promo_info = compute_profitable_promo(price_eur, cost_eur, discount_pct)

  if pole_key == "CASHFLOW_RAPIDE":
    ai_data = run_cashflow_rapide_ai(need, promo_info, SAFE_BASE_WALLET)
  elif groq_client:
    try:
      res = groq_client.chat.completions.create(
          model=GROQ_MODEL,
          messages=[
              {
                  "role": "system",
                  "content": (
                      f"Tu opères EXCLUSIVEMENT sur '{pole_key}' (feuille cible :"
                      f" {cfg['sheet']}). {cfg['role']} Réponds en JSON avec"
                      " les clés : offre, message_telegram, plan_action."
                  ),
              },
              {
                  "role": "user",
                  "content": (
                      f"Besoin : {need} | Promo : {json.dumps(promo_info, ensure_ascii=False)}"
                      f" | Coffre Safe : {SAFE_BASE_WALLET}"
                  ),
              },
          ],
          response_format={"type": "json_object"},
          temperature=0.25,
      )
      parsed = json.loads(res.choices[0].message.content or "{}")
      ai_data = {
          "ok": True,
          "provider": "groq",
          "model": GROQ_MODEL,
          "offre": parsed.get("offre", {}),
          "message_telegram": parsed.get("message_telegram", ""),
          "plan_action": parsed.get("plan_action", []),
      }
    except Exception as exc:
      ai_data = {
          "ok": False,
          "provider": "groq",
          "model": GROQ_MODEL,
          "error": str(exc),
      }
  else:
    ai_data = {
        "ok": False,
        "provider": "groq",
        "model": GROQ_MODEL,
        "error": "GROQ_API_KEY non configurée",
    }

  run_id = f"orch_{int(time.time())}"
  result = {
      "ok": True,
      "run_id": run_id,
      "agent": pole_key,
      "pole": pole_key,
      "feuille_cible": cfg["sheet"],
      "promo": promo_info,
      "ai": ai_data,
  }

  with _rate_lock:
    _orch_logs.append({
        "run_id": run_id,
        "pole": pole_key,
        "ai_ok": ai_data.get("ok", False),
        "timestamp": datetime.utcnow().isoformat(),
    })
    if len(_orch_logs) > 100:
      del _orch_logs[:-100]

  notify_telegram(
      f"[{pole_key}] Run {run_id} | Prix: {promo_info['prix_final_eur']} EUR"
      f" (marge {promo_info['marge_estimee_pct']}%)"
  )
  return result


# ==========================================
# 4. ROUTES API & WEBHOOKS
# ==========================================
@app.route("/health", methods=["GET"])
def health():
  return jsonify({
      "status": "online",
      "service": "ecoautomone-agency-ia",
      "groq_ready": bool(groq_client),
      "groq_model": GROQ_MODEL,
      "secret_ready": bool(get_expected_secret()),
      "safe_wallet_set": bool(SAFE_BASE_WALLET),
      "alchemy_rpc_set": bool(ALCHEMY_BASE_RPC),
      "timestamp": datetime.utcnow().isoformat(),
  }), 200


@app.route("/api/orders", methods=["POST"])
def create_order():
  data = request.get_json(silent=True) or {}
  customer_email = (
      data.get("customer_email") or "client@ecoautomone.local"
  ).strip()
  offer_title = (
      data.get("offer_title") or "Pack Cash-Flow Rapide"
  ).strip()
  amount_eur = float(data.get("amount_eur") or 97)
  order_id = f"CMD_{int(time.time())}_{uuid.uuid4().hex[:6]}"
  now_str = datetime.utcnow().isoformat()

  conn = get_db()
  conn.execute(
      """
      INSERT INTO orders (order_id, customer_email, offer_title, amount_eur, status, created_at, updated_at)
      VALUES (?, ?, ?, ?, 'EN_ATTENTE_PAIEMENT', ?, ?)
      """,
      (order_id, customer_email, offer_title, amount_eur, now_str, now_str),
  )
  conn.commit()

  return jsonify({
      "ok": True,
      "order_id": order_id,
      "status": "EN_ATTENTE_PAIEMENT",
      "amount_eur": amount_eur,
  }), 201


@app.route("/api/webhook/alchemy", methods=["POST"])
def api_webhook_alchemy():
  if not verify_secret(request):
    return jsonify({"ok": False, "error": "unauthorized"}), 401

  payload = request.get_json(silent=True) or {}
  activities = (payload.get("event") or {}).get("activity") or []
  safe_addr = (SAFE_BASE_WALLET or "").strip().lower()

  matched = []
  for act in activities:
    to_addr = (act.get("toAddress") or "").strip().lower()
    tx_hash = (act.get("hash") or "").strip()
    if tx_hash and safe_addr and to_addr == safe_addr:
      matched.append({
          "hash": tx_hash,
          "asset": act.get("asset") or "ETH",
          "value": act.get("value") or 0,
          "from": act.get("fromAddress") or "",
      })

  if not matched:
    return jsonify(
        {"ok": True, "ignored": True, "reason": "no_matching_safe_transfer"}
    ), 200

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
        SET status = 'PAYEE_ET_LIVREE', tx_hash = ?, updated_at = ?
        WHERE order_id = ?
        """,
        (tx_hash, datetime.utcnow().isoformat(), row["order_id"]),
    )
    conn.commit()
    notify_telegram(
        f"[PAIEMENT REÇU EN DIRECT - ALCHEMY]\n"
        f"Commande : {row['order_id']} ({row['offer_title']})\n"
        f"Reçu : {tx['value']} {tx['asset']}\n"
        f"Tx Hash : {tx_hash}\n"
        f"Statut : PAYEE_ET_LIVREE"
    )
    return jsonify({
        "ok": True,
        "order_id": row["order_id"],
        "status": "PAYEE_ET_LIVREE",
        "tx": tx,
    }), 200

  notify_telegram(
      f"[TRANSFERT SAFE DÉTECTÉ - ALCHEMY]\n"
      f"Reçu : {tx['value']} {tx['asset']}\n"
      f"De : {tx['from']}\n"
      f"Tx Hash : {tx_hash}\n"
      f"(Aucune commande EN_ATTENTE_PAIEMENT en cours)"
  )
  return jsonify(
      {"ok": True, "status": "detected_no_pending_order", "tx": tx}
  ), 200


@app.route("/api/webhook/orchestrator", methods=["POST"])
def api_webhook_orchestrator():
  if not verify_secret(request):
    return jsonify({"ok": False, "error": "unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  pole = (data.get("pole") or "CASHFLOW_RAPIDE").strip()
  result = run_isolated_pole(pole, data)
  return jsonify(result), 202


@app.route("/Execute", methods=["POST"])
def execute_route():
  if not verify_secret(request):
    return jsonify({"ok": False, "error": "unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  pole = (data.get("pole") or "CASHFLOW_RAPIDE").strip()
  result = run_isolated_pole(pole, data)
  return jsonify(result), 200


@app.route("/api/orchestrator/logs", methods=["GET"])
def orchestrator_logs():
  if not verify_secret(request):
    return jsonify({"ok": False, "error": "unauthorized"}), 401
  return jsonify({"ok": True, "logs": _orch_logs[-20:]}), 200

# ==========================================
# EXTENSION : 40 AGENTS (3 POLES), SCAN WEB/API & AUDIO+SEO
# ==========================================
POLE_AGENTS_REGISTRY = {
    "CASHFLOW_RAPIDE": [
        "01_radar_tendances_express",
        "02_offreur_flash_micro_sites",
        "03_chasseur_niches_marges",
        "04_moteur_rotation_strategie",
        "05_relance_conversion_1clic",
        "06_flash_promo_marge",
        "07_script_vente_express",
        "08_tunnel_paiement_rapide",
        "09_test_angle_marketing",
        "10_pack_visuel_express",
        "11_offre_decouverte_base",
        "12_upsell_immediat",
        "13_suivi_commandes_safe",
        "14_alerte_opportunite_flash",
        "15_optimisation_rotation",
        "16_bilan_cashflow_rapide",
    ],
    "ECOSYSTEM_B2B": [
        "17_architecture_b2b_sites_pro",
        "18_specialiste_btp_immo",
        "19_studio_audio_video_court",
        "20_grandes_marques_cobranding",
        "21_createur_jeux_experiences_3d",
        "22_createur_formations_ia",
        "23_moteur_abonnements_recurrents",
        "24_upsell_arbitral_b2b",
        "25_cadrage_devis_pro",
        "26_audit_tunnel_acquisition",
        "27_integration_api_partenaires",
        "28_automatisation_reporting_client",
        "29_securite_acces_comptes",
        "30_retention_comptes_cles",
        "31_synthese_ecosysteme_b2b",
    ],
    "ECOMMERCE_AUTO": [
        "32_chasseur_niches_marge_40plus",
        "33_drops_cobranding_auto",
        "34_apercu_3d_produit",
        "35_promos_controlees_marge",
        "36_relances_paniers_clients",
        "37_formations_ecommerce_ia",
        "38_fiche_produit_seo",
        "39_controle_stock_fournisseurs",
        "40_pilotage_rentabilite_auto",
    ],
}

WEB_SEARCH_API_URL = os.getenv("WEB_SEARCH_API_URL", "").strip()
WEB_SEARCH_API_KEY = os.getenv("WEB_SEARCH_API_KEY", "").strip()
WEB_SEARCH_CX = os.getenv("WEB_SEARCH_CX", "").strip()


def scan_web_and_apis(query: str, target_url: str = "", max_results: int = 5):
  """Scan sécurisé via API de recherche externe (ex. Google Search) et/ou URL cible."""
  results = {
      "query": query,
      "target_url": target_url,
      "api_results": [],
      "page_preview": None,
      "status": "ready",
  }

  if WEB_SEARCH_API_URL and WEB_SEARCH_API_KEY and query:
    try:
      params = {"q": query, "key": WEB_SEARCH_API_KEY, "num": max_results}
      if WEB_SEARCH_CX:
        params["cx"] = WEB_SEARCH_CX
      resp = requests.get(WEB_SEARCH_API_URL, params=params, timeout=10)
      if resp.status_code == 200:
        data = resp.json()
        items = data.get("items") or data.get("results") or []
        for item in items[:max_results]:
          results["api_results"].append({
              "title": item.get("title", ""),
              "link": item.get("link") or item.get("url", ""),
              "snippet": item.get("snippet") or item.get("description", ""),
          })
      else:
        results["api_error"] = f"HTTP {resp.status_code}"
    except Exception as exc:
      results["api_error"] = str(exc)
  else:
    results["api_note"] = (
        "API recherche externe non configurée (WEB_SEARCH_API_URL /"
        " WEB_SEARCH_API_KEY)"
    )

  if target_url and (
      target_url.startswith("https://") or target_url.startswith("http://")
  ):
    try:
      r_page = requests.get(
          target_url,
          headers={"User-Agent": "EcoAutomoneBot/1.0"},
          timeout=8,
      )
      text_clean = " ".join(r_page.text.split())
      results["page_preview"] = {
          "http_status": r_page.status_code,
          "excerpt": text_clean[:600],
      }
    except Exception as exc:
      results["page_error"] = str(exc)

  return results


def build_audio_seo_package(pole: str, need: str, scan_data: dict):
  """Génère un pack Audio (script court) + SEO structuré sans toucher aux autres pôles."""
  clean_need = need.strip()
  keywords = [
      w.strip(".,!?()[]{}\"'").lower()
      for w in clean_need.split()
      if len(w.strip(".,!?()[]{}\"'")) >= 4
  ][:6]
  main_kw = keywords[0] if keywords else pole.lower().replace("_", " ")

  seo_block = {
      "pole": pole,
      "mot_cle_principal": main_kw,
      "mots_cles_secondaires": keywords[1:5],
      "meta_title": f"{clean_need[:48]} | EcoAutomone Agency IA",
      "meta_description": (
          f"Solution {pole.replace('_', ' ').lower()} avec EcoAutomone Agency"
          f" IA : {clean_need[:115]}."
      ),
      "h1": clean_need[:80],
      "h2_suggeres": [
          f"Comment déployer {main_kw} rapidement",
          "Garanties, rentabilité et paiement sécurisé",
          "Prochaines étapes immédiates",
      ],
      "sources_scan_count": len(scan_data.get("api_results") or []),
  }

  audio_script = (
      f"[HOOK - 5s] Tu veux activer {main_kw} sans perdre de temps ? "
      f"[CORPS - 20s] Avec EcoAutomone Agency IA sur le pôle {pole}, on va"
      f" droit à l'essentiel : {clean_need}. "
      f"[CTA - 5s] Passe à l'action maintenant et valide ton accès"
      " directement."
  )

  return {
      "seo": seo_block,
      "audio_script": audio_script,
  }


@app.route("/api/agency/suite", methods=["POST"])
def api_agency_suite():
  if not verify_secret(request):
    return jsonify({"ok": False, "error": "unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  pole = (data.get("pole") or "CASHFLOW_RAPIDE").strip()
  if pole not in POLE_CONFIG:
    pole = "CASHFLOW_RAPIDE"

  need = (data.get("need") or "Offre express EcoAutomone Agency IA").strip()
  query = (data.get("query") or need).strip()
  target_url = (data.get("target_url") or "").strip()

  scan_data = scan_web_and_apis(query=query, target_url=target_url)
  audio_seo = build_audio_seo_package(pole=pole, need=need, scan_data=scan_data)
  pole_exec = run_isolated_pole(
      pole,
      {
          **data,
          "pole": pole,
          "need": (
              f"{need} | Contexte SEO/Scan : {audio_seo['seo']['meta_title']}"
          ),
      },
  )

  return jsonify({
      "ok": True,
      "agency": "EcoAutomone Agency IA",
      "pole": pole,
      "pole_agents_count": len(POLE_AGENTS_REGISTRY.get(pole, [])),
      "total_agents_registry": sum(
          len(v) for v in POLE_AGENTS_REGISTRY.values()
      ),
      "agents_in_pole": POLE_AGENTS_REGISTRY.get(pole, []),
      "web_scan": scan_data,
      "audio_seo": audio_seo,
      "orchestrator_result": pole_exec,
  }), 200

# ==========================================
# 5. PORTE DE DEMARRAGE DU SERVEUR
# ==========================================
if __name__ == "__main__":
  port = int(os.getenv("PORT", "8080"))
  app.run(host="0.0.0.0", port=port)
