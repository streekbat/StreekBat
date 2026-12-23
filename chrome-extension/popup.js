const SHARDS_REGISTRY_URLS = [
  "https://streekbat.github.io/StreekBat/shards.json",
  "https://raw.githubusercontent.com/streekbat/StreekBat/main/docs/shards.json"
];
const FALLBACK_SHARD = {
  id: "shard-1",
  url: "https://streek-bat-pi.vercel.app"
};

function cleanUrl(u) {
  return (u || "").trim().replace(/\/$/, "");
}

async function fetchActiveShards() {
  for (const regUrl of SHARDS_REGISTRY_URLS) {
    try {
      const res = await fetch(regUrl, { cache: "no-store" });
      if (!res.ok) continue;
      const data = await res.json();
      const active = (data.shards || [])
        .filter((s) => s && s.active !== false && s.url)
        .map((s) => ({ id: s.id || "shard", url: cleanUrl(s.url) }));
      if (active.length > 0) return active;
    } catch (_) {
      // Try next registry mirror
    }
  }
  return [FALLBACK_SHARD];
}

async function buildCandidateShards(email, customUrl, saved) {
  if (customUrl) {
    return [{ id: "custom", url: customUrl }];
  }

  // Returning user with same email sticks to their assigned shard first
  if (saved.assignedEmail === email && saved.assignedShardUrl) {
    return [{ id: saved.assignedShardId || "assigned", url: cleanUrl(saved.assignedShardUrl) }];
  }

  const registryShards = await fetchActiveShards();
  const available = [];
  const unknown = [];

  for (const shard of registryShards) {
    try {
      const res = await fetch(`${shard.url}/capacity`, { cache: "no-store" });
      if (!res.ok) {
        unknown.push(shard);
        continue;
      }
      const cap = await res.json();
      if (cap.accepting_new) {
        available.push(shard);
      }
    } catch (_) {
      unknown.push(shard);
    }
  }

  return available.length > 0 ? available : unknown;
}

document.addEventListener("DOMContentLoaded", async () => {
  const saved = await chrome.storage.local.get([
    "assignedEmail",
    "chatId",
    "preferredLang",
    "assignedShardId",
    "assignedShardUrl",
    "customBackendUrl"
  ]);

  if (saved.assignedEmail) document.getElementById("email").value = saved.assignedEmail;
  if (saved.chatId) document.getElementById("chatId").value = saved.chatId;
  if (saved.preferredLang) document.getElementById("lang").value = saved.preferredLang;
  if (saved.customBackendUrl) document.getElementById("backendUrl").value = saved.customBackendUrl;

  if (saved.assignedShardId && saved.assignedShardUrl) {
    document.getElementById("shardBadge").textContent =
      `Assigned Shard: ${saved.assignedShardId} (${saved.assignedShardUrl.replace(/^https?:\/\//, "")})`;
  }
});

document.getElementById("syncBtn").addEventListener("click", async () => {
  const btn = document.getElementById("syncBtn");
  const statusEl = document.getElementById("status");
  const badgeEl = document.getElementById("shardBadge");

  statusEl.style.color = "#333";
  statusEl.textContent = "Reading LeetCode cookies...";

  const customUrl = cleanUrl(document.getElementById("backendUrl").value);
  const email = document.getElementById("email").value.trim().toLowerCase();
  const chatId = parseInt(document.getElementById("chatId").value.trim(), 10);
  const preferredLang = document.getElementById("lang").value;

  if (!email || Number.isNaN(chatId)) {
    statusEl.style.color = "#b71c1c";
    statusEl.textContent = "Please enter a valid email and numeric Telegram Chat ID.";
    return;
  }

  const allCookies = await chrome.cookies.getAll({ domain: "leetcode.com" });
  const sessCookie = allCookies.find((c) => c.name === "LEETCODE_SESSION");
  const csrfCookie = allCookies.find((c) => c.name === "csrftoken");

  if (!sessCookie || !csrfCookie) {
    statusEl.style.color = "#b71c1c";
    statusEl.textContent = `Cookies nahi mili (session: ${Boolean(sessCookie)}, csrf: ${Boolean(csrfCookie)}). Normal Chrome tab mein leetcode.com par login karke page refresh kijiye.`;
    return;
  }

  btn.disabled = true;
  try {
    statusEl.textContent = "Finding best available shard...";
    const saved = await chrome.storage.local.get(["assignedEmail", "assignedShardId", "assignedShardUrl"]);
    const candidates = await buildCandidateShards(email, customUrl, saved);

    if (candidates.length === 0) {
      statusEl.style.color = "#b71c1c";
      statusEl.textContent = "All shards are currently at full capacity. Please wait for the next batch or self-host StreekBat.";
      return;
    }

    let lastError = "No shard accepted the connection.";
    for (const shard of candidates) {
      statusEl.textContent = `Syncing encrypted session to ${shard.id}...`;
      try {
        const res = await fetch(`${shard.url}/connect`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            email,
            telegram_chat_id: chatId,
            leetcode_session: sessCookie.value,
            csrf_token: csrfCookie.value,
            preferred_lang: preferredLang,
            auto_fallback_consent: true
          })
        });
        const data = await res.json();

        if (data.connected) {
          const finalShardId = data.shard_id || shard.id;
          await chrome.storage.local.set({
            assignedEmail: email,
            chatId: String(chatId),
            preferredLang,
            assignedShardId: finalShardId,
            assignedShardUrl: shard.url,
            customBackendUrl: customUrl
          });
          badgeEl.textContent = `Assigned Shard: ${finalShardId} (${shard.url.replace(/^https?:\/\//, "")})`;
          statusEl.style.color = "#1b5e20";
          statusEl.textContent = `Connected! LeetCode user: ${data.username} (${finalShardId})`;
          return;
        }

        if (data.shard_full) {
          lastError = data.detail || `${shard.id} is full.`;
          continue; // Automatically try next open shard
        }

        statusEl.style.color = "#b71c1c";
        statusEl.textContent = "Sync failed: " + JSON.stringify(data.detail || data);
        return;
      } catch (err) {
        lastError = `Network error on ${shard.id}: ${err.message}`;
      }
    }

    statusEl.style.color = "#b71c1c";
    statusEl.textContent = lastError;
  } finally {
    btn.disabled = false;
  }
});
