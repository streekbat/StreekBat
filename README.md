# StreekBat MVP (Complete Starter Pack)

Zero-cost LeetCode streak rescue platform for your first 25 students:
- FastAPI backend + AES-256-GCM cookie vault (`main.py`, `crypto.py`)
- LeetCode `curl_cffi` client with auto cookie refresh (`leetcode_client.py`)
- Groq AI solver with clean human-style output (`solver.py`)
- 8:00 AM Resend audit emailer (`emailer.py`)
- GitHub Actions cron scheduler for 10 AM, 5 PM, 10 PM, 10:30 PM, 11 PM, 11:30 PM, 8 AM IST (`.github/workflows/scheduler.yml`)
- Unpacked Chrome Extension for 1-click LeetCode session sync (`chrome-extension/`)

## Step-by-Step Setup (Unzip ke baad)

### 1. Unzip aur auto-setup chalaiye
```bash
unzip streak-rescue-v2.zip
cd streak-rescue
chmod +x setup.sh
./setup.sh
```
*(Yeh script automatically `venv` banayegi, dependencies install karegi, `.env` create karegi aur fresh `ENCRYPTION_KEY` daal degi.)*

### 2. `.env` file mein apni keys paste kijiye
`.env` open karke yeh values daaliye:
- `DATABASE_URL` (Neon PostgreSQL se)
- `GROQ_API_KEY` (console.groq.com se)
- `TELEGRAM_BOT_TOKEN` (`@BotFather` se) aur `TEST_TELEGRAM_CHAT_ID` (`@userinfobot` se)
- `RESEND_API_KEY` (resend.com se - morning audit emails ke liye)
- `TEST_LEETCODE_SESSION` aur `TEST_CSRF_TOKEN` (Chrome DevTools -> Application -> Cookies -> leetcode.com se)

### 3. Database tables banaiye
`schema.sql` ka code copy karke Neon PostgreSQL ke SQL Editor mein ek baar run kar dijiye.

### 4. Local testing chalaiye
1. Sirf LeetCode session check:
   ```bash
   source venv/bin/activate
   python3 poc_leetcode.py
   ```
2. Full API + AI Solver + Telegram test:
   ```bash
   source venv/bin/activate
   uvicorn main:app --reload
   ```
   Browser mein `http://127.0.0.1:8000/test-poc` kholiye (`DRY_RUN=true` hone se kuch galti se submit nahi hoga).

### 5. Chrome Extension test (Optional)
1. Chrome mein `chrome://extensions` kholiye.
2. Top-right par **Developer mode** on kijiye.
3. **Load unpacked** par click karke `streak-rescue/chrome-extension` folder select kijiye.
4. `leetcode.com` par logged-in rehte hue extension click karke apna email aur Telegram Chat ID daaliye.

### 6. Live deploy (Render + GitHub Actions)
1. Is folder ko GitHub repo par push kijiye (`.env` automatically ignored hai).
2. Render.com par Web Service banaiye (Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`) aur `.env` ke variables wahan Environment mein add kijiye.
3. GitHub repo -> Settings -> Secrets -> Actions mein `BACKEND_URL` aur `CRON_SECRET` add kijiye.
4. Telegram webhook set kijiye:
   `https://api.telegram.org/bot<BOT_TOKEN>/setWebhook?url=<BACKEND_URL>/telegram/webhook`
