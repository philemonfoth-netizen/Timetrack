const ALARM_NAME = "timetrack-minute";
let operationQueue = Promise.resolve();

function serialize(operation) {
  operationQueue = operationQueue.then(operation).catch((error) => {
    console.error("Timetrack browser client failed:", error);
  });
  return operationQueue;
}

async function credentials() {
  const state = await chrome.storage.local.get(["serverUrl", "deviceToken"]);
  return state.serverUrl && state.deviceToken ? state : null;
}

async function api(path, options = {}) {
  const auth = await credentials();
  if (!auth) throw new Error("Pair this browser with a Timetrack server first.");
  const response = await fetch(`${auth.serverUrl}${path}`, {
    ...options,
    headers: {
      Authorization: `Bearer ${auth.deviceToken}`,
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers
    }
  });
  if (!response.ok) {
    throw new Error(`${path} returned HTTP ${response.status}: ${await response.text()}`);
  }
  return response.status === 204 ? null : response.json();
}

async function pairBrowser(payload) {
  let serverUrl;
  try {
    const parsedUrl = new URL(payload.serverUrl.trim());
    if (!["http:", "https:"].includes(parsedUrl.protocol)) {
      throw new Error("Use an http:// or https:// server URL.");
    }
    serverUrl = parsedUrl.href.replace(/\/+$/, "");
  } catch (error) {
    if (error instanceof TypeError) throw new Error("Enter a valid server URL, including http:// or https://.");
    throw error;
  }

  let response;
  try {
    response = await fetch(`${serverUrl}/api/devices/register`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: payload.name,
        platform: "browser",
        pairing_token: payload.pairingToken
      })
    });
  } catch {
    throw new Error(
      `Firefox could not connect to ${serverUrl}. Check the URL and allow HTTP access for this local server in Firefox's HTTPS-Only settings.`
    );
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(result.detail || `Server returned HTTP ${response.status}`);
  }
  if (!result.device_id || !result.device_token) {
    throw new Error("The server response did not contain a device token.");
  }
  await chrome.storage.local.set({
    serverUrl,
    deviceId: result.device_id,
    deviceToken: result.device_token
  });
  serialize(transition);
  return { deviceId: result.device_id };
}

function hostnameFromUrl(url) {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.hostname.toLowerCase() : null;
  } catch {
    return null;
  }
}

async function activeTabInfo() {
  const focusedWindow = await chrome.windows.getLastFocused();
  if (!focusedWindow.focused) return null;
  const tabs = await chrome.tabs.query({ active: true, windowId: focusedWindow.id });
  const tab = tabs[0];
  const domain = tab ? hostnameFromUrl(tab.url || "") : null;
  if (!domain) return null;
  const rawIconUrl = tab.favIconUrl || "";
  let iconUrl = null;
  if (rawIconUrl.length <= 200000 && rawIconUrl.startsWith("data:image/png;base64,")) {
    iconUrl = rawIconUrl;
  } else if (rawIconUrl.length <= 200000) {
    try {
      const parsedIconUrl = new URL(rawIconUrl);
      if (["http:", "https:"].includes(parsedIconUrl.protocol)) iconUrl = parsedIconUrl.href;
    } catch {
      // Some browser-internal favicon URLs are not available to the dashboard.
    }
  }
  return {
    domain,
    displayName: tab.title?.trim() || domain,
    iconUrl
  };
}

function currentIso(startedAt) {
  return new Date(startedAt).toISOString();
}

async function saveElapsed() {
  const stored = await chrome.storage.local.get(["current", "pendingRecords", "localUsage"]);
  const current = stored.current;
  const now = Date.now();
  if (!current?.domain || !current.focused) return;
  const seconds = Math.floor((now - current.startedAt) / 1000);
  if (seconds < 1) return;
  const record = {
    app_id: `website:${current.domain}`,
    started_at: currentIso(current.startedAt),
    duration_seconds: seconds,
    display_name: current.displayName,
    icon_url: current.iconUrl
  };
  const pendingRecords = [...(stored.pendingRecords || []), record];
  const localUsage = { ...(stored.localUsage || {}) };
  localUsage[current.domain] = (localUsage[current.domain] || 0) + seconds;
  await chrome.storage.local.set({
    pendingRecords,
    localUsage,
    current: { ...current, startedAt: current.startedAt + seconds * 1000 }
  });
}

async function flushRecords() {
  let { pendingRecords = [] } = await chrome.storage.local.get("pendingRecords");
  if (!pendingRecords.length) return;
  while (pendingRecords.length) {
    const batch = pendingRecords.slice(0, 100);
    await api("/api/usage", {
      method: "POST",
      body: JSON.stringify({ records: batch })
    });
    pendingRecords = pendingRecords.slice(batch.length);
    await chrome.storage.local.set({ pendingRecords });
  }
  await chrome.storage.local.set({ localUsage: {} });
}

async function refreshConfig() {
  const config = await api("/api/client/config");
  await chrome.storage.local.set({ config });
  return config;
}

function domainLimitReached(domain, config, localUsage) {
  return (config?.trackers || []).some((tracker) => {
    if (tracker.kind !== "website" || !tracker.enabled || !tracker.category_enabled) return false;
    const matches = domain === tracker.app_id || domain.endsWith(`.${tracker.app_id}`);
    const localSeconds = Object.entries(localUsage)
      .filter(([usedDomain]) => usedDomain === tracker.app_id || usedDomain.endsWith(`.${tracker.app_id}`))
      .reduce((total, [, seconds]) => total + seconds, 0);
    return matches && tracker.used_seconds + localSeconds >= tracker.daily_limit_seconds;
  });
}

async function applyToTab(tabId, domain, config, localUsage) {
  if (!domain) return;
  const isBlocked = domainLimitReached(domain, config, localUsage);
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      func: (blocked) => {
        const existing = document.getElementById("timetrack-blocking-overlay");
        if (!blocked) {
          existing?.remove();
          return;
        }
        if (existing) return;
        const overlay = document.createElement("div");
        overlay.id = "timetrack-blocking-overlay";
        Object.assign(overlay.style, {
          position: "fixed", inset: "0", zIndex: "2147483647", display: "grid",
          placeItems: "center", background: "rgba(15,16,25,.96)", color: "#f2f0ff",
          font: "16px system-ui,sans-serif", textAlign: "center", padding: "24px"
        });
        const card = document.createElement("div");
        Object.assign(card.style, {
          maxWidth: "480px", padding: "44px", borderRadius: "20px", background: "#242536",
          boxShadow: "0 24px 80px rgba(0,0,0,.4)"
        });
        const title = document.createElement("h1");
        title.textContent = "Time is up";
        title.style.fontSize = "30px";
        const detail = document.createElement("p");
        detail.textContent = `${location.hostname} has reached its Timetrack limit.`;
        detail.style.color = "#c5c3d6";
        const button = document.createElement("button");
        button.textContent = "Leave website";
        Object.assign(button.style, {
          border: "0", borderRadius: "8px", padding: "12px 20px", color: "white",
          background: "#6b63dc", font: "inherit", cursor: "pointer", marginTop: "16px"
        });
        button.addEventListener("click", () => location.replace("about:blank"));
        card.append(title, detail, button);
        overlay.append(card);
        document.documentElement.append(overlay);
      },
      args: [isBlocked]
    });
  } catch (error) {
    if (!/No tab with id|Cannot access contents of url|Cannot access a chrome:\/\//i.test(error.message)) {
      console.error("Could not update website blocking overlay:", error);
    }
  }
}

async function applyToCurrentTab(config) {
  const focusedWindow = await chrome.windows.getLastFocused();
  if (!focusedWindow.focused) return;
  const tabs = await chrome.tabs.query({ active: true, windowId: focusedWindow.id });
  if (!tabs[0]?.id) return;
  const local = await chrome.storage.local.get("localUsage");
  await applyToTab(tabs[0].id, hostnameFromUrl(tabs[0].url || ""), config, local.localUsage || {});
}

async function transition() {
  if (!(await credentials())) return;
  await saveElapsed();
  const tabInfo = await activeTabInfo();
  const now = Date.now();
  await chrome.storage.local.set({
    current: tabInfo ? { ...tabInfo, startedAt: now, focused: true } : null
  });
  if (tabInfo) {
    try {
      await api("/api/metadata", {
        method: "POST",
        body: JSON.stringify({
          app_id: `website:${tabInfo.domain}`,
          display_name: tabInfo.displayName,
          icon_url: tabInfo.iconUrl
        })
      });
    } catch (error) {
      console.error("Could not update website title and icon:", error);
    }
  }
  const config = await refreshConfig();
  const local = await chrome.storage.local.get("localUsage");
  const focusedWindow = await chrome.windows.getLastFocused();
  if (focusedWindow.focused) {
    const tabs = await chrome.tabs.query({ active: true, windowId: focusedWindow.id });
    if (tabs[0]?.id) await applyToTab(tabs[0].id, domain, config, local.localUsage || {});
  }
}

async function tick() {
  if (!(await credentials())) return;
  await saveElapsed();
  await flushRecords();
  const config = await refreshConfig();
  const local = await chrome.storage.local.get("localUsage");
  await applyToCurrentTab(config, local.localUsage || {});
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create(ALARM_NAME, { periodInMinutes: 1 });
  serialize(transition);
});
chrome.runtime.onStartup.addListener(() => serialize(transition));
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message?.type === "pair") {
    pairBrowser(message.payload).then(
      (result) => sendResponse({ ok: true, ...result }),
      (error) => sendResponse({ ok: false, error: error.message })
    );
    return true;
  }
  if (message?.type === "refresh") serialize(transition);
});
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) serialize(tick);
});
chrome.tabs.onActivated.addListener(() => serialize(transition));
chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
  if (tab.active && (changeInfo.url || changeInfo.status === "complete")) serialize(transition);
});
chrome.windows.onFocusChanged.addListener(() => serialize(transition));
chrome.tabs.onRemoved.addListener(() => serialize(transition));

chrome.alarms.create(ALARM_NAME, { periodInMinutes: 1 });
serialize(transition);
