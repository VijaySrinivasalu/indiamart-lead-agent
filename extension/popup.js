const DEFAULT_API_BASE = "https://indiamart-lead-agent-4ul7zhk4lq-el.a.run.app";

const statusEl = document.getElementById("status");
const apiBaseInput = document.getElementById("apiBase");
const passwordInput = document.getElementById("password");
const openDashLink = document.getElementById("openDash");
const saveSyncBtn = document.getElementById("saveSync");

function updateStatus(res) {
  if (!statusEl) return;
  if (res.lastError) {
    statusEl.className = "err";
    statusEl.textContent = res.lastError;
  } else if (res.lastSync) {
    statusEl.className = "";
    statusEl.textContent = `Last sync: ${res.syncedCount || 0} leads at ${res.lastSync}`;
  }
}

chrome.storage?.local?.get(
  ["apiBase", "dashboardPassword", "lastSync", "syncedCount", "lastError"],
  (res) => {
    const base = (res.apiBase || DEFAULT_API_BASE).replace(/\/+$/, "");
    if (apiBaseInput) apiBaseInput.value = base;
    if (passwordInput && res.dashboardPassword) passwordInput.value = res.dashboardPassword;
    if (openDashLink) openDashLink.href = `${base}/dashboard`;
    updateStatus(res);
  }
);

saveSyncBtn?.addEventListener("click", () => {
  const base = (apiBaseInput?.value || DEFAULT_API_BASE).trim().replace(/\/+$/, "");
  const pwd = passwordInput?.value || "";
  if (openDashLink) openDashLink.href = `${base}/dashboard`;

  chrome.storage?.local?.set({ apiBase: base, dashboardPassword: pwd, lastError: "" }, () => {
    chrome.tabs?.query({ active: true, currentWindow: true }, (tabs) => {
      const tabId = tabs?.[0]?.id;
      if (!tabId) return;
      chrome.tabs.sendMessage(tabId, { action: "syncNow" }, () => {
        setTimeout(() => {
          chrome.storage.local.get(["lastSync", "syncedCount", "lastError"], updateStatus);
        }, 800);
      });
    });
  });
});
