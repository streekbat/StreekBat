document.getElementById("syncBtn").addEventListener("click", async () => {
  const statusEl = document.getElementById("status");
  statusEl.style.color = "#333";
  statusEl.textContent = "Reading LeetCode cookies...";

  const backendUrl = document.getElementById("backendUrl").value.trim().replace(/\/$/, "");
  const email = document.getElementById("email").value.trim();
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

  statusEl.textContent = "Syncing encrypted session to backend...";
  try {
    const res = await fetch(`${backendUrl}/connect`, {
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
      statusEl.style.color = "#1b5e20";
      statusEl.textContent = `Connected! LeetCode user: ${data.username}`;
    } else {
      statusEl.style.color = "#b71c1c";
      statusEl.textContent = "Sync failed: " + JSON.stringify(data.detail || data);
    }
  } catch (err) {
    statusEl.style.color = "#b71c1c";
    statusEl.textContent = "Network error: " + err.message;
  }
});
