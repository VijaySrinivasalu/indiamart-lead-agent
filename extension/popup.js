chrome.storage?.local?.get(["lastSync", "syncedCount"], (res) => {
  const el = document.getElementById("status");
  if (el && res.lastSync) {
    el.textContent = `Last sync: ${res.syncedCount || 0} leads at ${res.lastSync}`;
  }
});
