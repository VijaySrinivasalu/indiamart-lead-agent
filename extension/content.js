(() => {
  const DEFAULT_API_BASE = "https://indiamart-lead-agent-4ul7zhk4lq-el.a.run.app";

  function extractLiveCard(el, idx) {
    const ctaBtn = el.querySelector("button.BuyLdC_btn.ctaPost[data-lead-id]");
    const qid =
      ctaBtn?.getAttribute("data-lead-id") ||
      el.getAttribute("data-lead-id") ||
      el.id ||
      `PORTAL-${Date.now()}-${idx}`;

    const product = (
      el.querySelector(".BuyLdC_brd > span.BuyLdC_m6")?.textContent || ""
    ).trim();

    const locNodes = Array.from(el.querySelectorAll(".BuyLdC_time_loc strong.BuyLdC_tltpw"));
    const city = (locNodes[0]?.textContent || "").replace(/,+$/, "").trim();
    const state = (locNodes[1]?.textContent || "").replace(/,+$/, "").trim();

    const note = (
      el.querySelector(".BuyLdC_brd p:not(.MrLdsB_retailmsg) em")?.textContent || ""
    ).trim();

    const specs = Array.from(el.querySelectorAll("ul.SLC_dflxG > li.BuyLdC_isqdet"))
      .map((li) => {
        const label = (li.querySelector("span.SLC_c0")?.textContent || "").replace(/:\s*$/, "").trim();
        const val = (li.querySelector("strong")?.textContent || "").trim();
        if (label && val) return `${label}: ${val}`;
        return (li.textContent || "").replace(/\s+/g, " ").trim();
      })
      .filter(Boolean);

    const retailWarn = (el.querySelector("p.MrLdsB_retailmsg")?.textContent || "").trim();
    const messageParts = [];
    if (note) messageParts.push(note);
    if (specs.length) messageParts.push(specs.join(" | "));
    if (retailWarn) messageParts.push(retailWarn);

    return {
      el,
      payload: {
        UNIQUE_QUERY_ID: qid,
        QUERY_TYPE: "B",
        SENDER_NAME: "",
        SENDER_MOBILE: "",
        SENDER_CITY: city,
        SENDER_STATE: state,
        QUERY_PRODUCT_NAME: product,
        QUERY_MESSAGE: messageParts.join(" — "),
      },
    };
  }

  function extractMockCard(el, idx) {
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
  }

  function extractCards() {
    const liveCards = Array.from(
      document.querySelectorAll('div.BuyLdC_cont[id^="BLCard"]')
    ).filter((el) => Boolean(el.querySelector("button.BuyLdC_btn.ctaPost[data-lead-id]")));

    if (liveCards.length > 0) {
      return liveCards
        .map(extractLiveCard)
        .filter((c) => c.payload.QUERY_PRODUCT_NAME || c.payload.QUERY_MESSAGE);
    }

    const mockCards = Array.from(
      document.querySelectorAll(".buylead-card, [data-lead-id]:not(button), .bl_card")
    );
    return mockCards
      .map(extractMockCard)
      .filter((c) => c.payload.QUERY_PRODUCT_NAME || c.payload.QUERY_MESSAGE);
  }

  function applyBadge(el, text, bgColor) {
    let badge = el.querySelector(".aaas-copilot-badge");
    if (!badge) {
      badge = document.createElement("div");
      badge.className = "aaas-copilot-badge";
      badge.style.cssText =
        "margin-top:8px;padding:5px 10px;border-radius:6px;font-size:12px;font-weight:600;display:inline-block;letter-spacing:0.1px;";
      el.appendChild(badge);
    }
    badge.style.background = bgColor;
    badge.style.color = "#ffffff";
    badge.textContent = text;
  }

  function applyResultBadge(el, result) {
    const isMatch =
      result.lead_status === "ELIGIBLE" ||
      result.lead_status === "ACK_SENT" ||
      result.lead_status === "CONSUMED";
    const bg = isMatch ? "#16a34a" : "#475569";
    const label = isMatch
      ? `AaaS Match (${result.score || 0}/100) — Synced #${result.lead_id}`
      : `Filtered (${result.lead_status}): ${result.reason || "Skipped"}`;
    applyBadge(el, label, bg);
  }

  function getSettings() {
    return new Promise((resolve) => {
      if (!chrome.storage?.local) {
        resolve({ apiBase: DEFAULT_API_BASE, dashboardPassword: "" });
        return;
      }
      chrome.storage.local.get(["apiBase", "dashboardPassword"], (res) => {
        resolve({
          apiBase: (res.apiBase || DEFAULT_API_BASE).replace(/\/+$/, ""),
          dashboardPassword: res.dashboardPassword || "",
        });
      });
    });
  }

  let syncInFlight = false;

  async function syncVisibleLeads() {
    if (syncInFlight) return;
    const cards = extractCards();
    if (!cards.length) return;

    syncInFlight = true;
    try {
      const { apiBase, dashboardPassword } = await getSettings();
      const headers = { "Content-Type": "application/json" };
      if (dashboardPassword) {
        headers.Authorization = `Basic ${btoa(`admin:${dashboardPassword}`)}`;
      }

      const resp = await fetch(`${apiBase}/indiamart/portal-batch`, {
        method: "POST",
        headers,
        body: JSON.stringify({ leads: cards.map((c) => c.payload) }),
      });

      if (resp.status === 401) {
        cards.forEach((c) =>
          applyBadge(c.el, "AaaS: Set Dashboard Password in Extension Popup", "#d97706")
        );
        chrome.storage?.local?.set({
          lastError: "Unauthorized (401) — enter Dashboard Password in popup",
        });
        return;
      }
      if (!resp.ok) {
        chrome.storage?.local?.set({
          lastError: `Sync failed (HTTP ${resp.status})`,
        });
        return;
      }

      const data = await resp.json();
      (data.results || []).forEach((res, i) => {
        if (cards[i]) applyResultBadge(cards[i].el, res);
      });
      chrome.storage?.local?.set({
        lastSync: new Date().toLocaleTimeString(),
        syncedCount: cards.length,
        lastError: "",
      });
    } catch (_err) {
      chrome.storage?.local?.set({
        lastError: "Network error reaching Command Center",
      });
    } finally {
      syncInFlight = false;
    }
  }

  // Re-sync when IndiaMART dynamically loads more BuyLead cards on scroll/filter
  let debounceTimer = null;
  const observer = new MutationObserver(() => {
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(syncVisibleLeads, 900);
  });
  if (document.body) {
    observer.observe(document.body, { childList: true, subtree: true });
  }

  chrome.runtime?.onMessage?.addListener((msg, _sender, sendResponse) => {
    if (msg?.action === "syncNow") {
      syncVisibleLeads().then(() => sendResponse({ ok: true }));
      return true;
    }
    return false;
  });

  syncVisibleLeads();
})();
