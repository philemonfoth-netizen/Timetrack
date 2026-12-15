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
    const result = await new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({
        type: "pair",
        payload: { serverUrl, name, pairingToken }
      }, (response) => {
        if (chrome.runtime.lastError) {
          reject(new Error(chrome.runtime.lastError.message));
        } else if (!response?.ok) {
          reject(new Error(response?.error || "Pairing failed."));
        } else {
          resolve(response);
        }
      });
    });
    document.querySelector("#pairing-token").value = "";
    status.textContent = `Paired as ${result.deviceId}. Website tracking and limits are active.`;
  } catch (error) {
    status.textContent = `Pairing failed: ${error.message}`;
  }
});
