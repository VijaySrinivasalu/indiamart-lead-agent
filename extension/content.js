(() => {
  const API_BASE = "http://127.0.0.1:8095";

  function extractCards() {
    // Supports both our local mock portal (.buylead-card) and IndiaMART seller portal selectors
    const cards = Array.from(document.querySelectorAll(".buylead-card, [data-lead-id], .bl_card"));
    return cards.map((el, idx) => {
      const qid = el.getAttribute("data-lead-id") || el.dataset.qid || `PORTAL-${Date.now()}-${idx}`;
      const product = (el.querySelector(".lead-product, .pnm, h3")?.textContent || "").trim();
      const message = (el.querySelector(".lead-message, .desc, p")?.textContent || "").trim();
      const city = (el.querySelector(".lead-city, .city")?.textContent || "").trim();
      const state = (el.querySelector(".lead-state, .state")?.textContent || "").trim();
      const buyer = (el.querySelector(".lead-buyer, .buyer")?.textContent || "").trim();
      const mobile = (el.querySelector(".lead-mobile, .mobile")?.textContent || "").trim();
      return {
        el,
        payload: {
          UNIQUE_QUERY_ID: qid,
          QUERY_TYPE: "B",
          SENDER_NAME: buyer,
          SENDER_MOBILE: mobile,
          SENDER_CITY: city,
          SENDER_STATE: state,
          QUERY_PRODUCT_NAME: product,
          QUERY_MESSAGE: message,
        },
      };
    }).filter((c) => c.payload.QUERY_PRODUCT_NAME || c.payload.QUERY_MESSAGE);
  }

  function applyBadge(el, result) {
    let badge = el.querySelector(".aaas-copilot-badge");
    if (!badge) {
      badge = document.createElement("div");
      badge.className = "aaas-copilot-badge";
      badge.style.cssText = "margin-top:8px;padding:4px 10px;border-radius:6px;font-size:12px;font-weight:600;display:inline-block;";
      el.appendChild(badge);
    }
    const isMatch = result.lead_status === "ELIGIBLE" || result.lead_status === "ACK_SENT" || result.lead_status === "CONSUMED";
    badge.style.background = isMatch ? "#16a34a" : "#475569";
    badge.style.color = "#ffffff";
    badge.textContent = isMatch
      ? `AaaS Match (${result.score || 0}/100) — Synced #${result.lead_id}`
      : `Filtered (${result.lead_status}): ${result.reason || "Skipped"}`;
  }

  async function syncVisibleLeads() {
    const cards = extractCards();
    if (!cards.length) return;
    try {
      const resp = await fetch(`${API_BASE}/indiamart/portal-batch`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ leads: cards.map((c) => c.payload) }),
      });
      if (!resp.ok) return;
      const data = await resp.json();
      (data.results || []).forEach((res, i) => {
        if (cards[i]) applyBadge(cards[i].el, res);
      });
      chrome.storage?.local?.set({
        lastSync: new Date().toLocaleTimeString(),
        syncedCount: cards.length,
      });
    } catch (_err) {
      // Server offline; stay silent on page
    }
  }

  syncVisibleLeads();
})();
