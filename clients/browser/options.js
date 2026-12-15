const form = document.querySelector("#pairing-form");
const status = document.querySelector("#status");
const serverInput = document.querySelector("#server");

chrome.storage.local.get(["serverUrl", "deviceId"], (saved) => {
  if (saved.serverUrl) serverInput.value = saved.serverUrl;
  if (saved.deviceId) status.textContent = `This browser is paired as ${saved.deviceId}. Pair again to replace it.`;
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  status.textContent = "Pairing…";
  const serverUrl = serverInput.value.trim().replace(/\/+$/, "");
  const name = document.querySelector("#name").value.trim();
  const pairingToken = document.querySelector("#pairing-token").value;
  try {
    const response = await fetch(`${serverUrl}/api/devices/register`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, platform: "browser", pairing_token: pairingToken })
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || `Server returned HTTP ${response.status}`);
    await chrome.storage.local.set({
      serverUrl,
      deviceId: result.device_id,
      deviceToken: result.device_token
    });
    document.querySelector("#pairing-token").value = "";
    status.textContent = "Paired. Website tracking and limits are active.";
    chrome.runtime.sendMessage({ type: "refresh" });
  } catch (error) {
    status.textContent = `Pairing failed: ${error.message}`;
  }
});
