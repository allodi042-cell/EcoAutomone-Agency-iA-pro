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
        statut: "Visuel actif — paiement direct sans Stripe à finaliser côté passerelle carte ; le flux Crypto / Safe est actif ci-dessous."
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

