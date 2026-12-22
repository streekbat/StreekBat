#!/usr/bin/env bash
set -e

echo "Setting up StreekBat..."
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
  KEY=$(python3 generate_key.py | cut -d'=' -f2)
  python3 -c "p=open('.env').read().replace('ENCRYPTION_KEY=', 'ENCRYPTION_KEY=$KEY', 1); open('.env','w').write(p)"
  echo "Created .env with a fresh AES-256 ENCRYPTION_KEY."
else
  echo ".env already exists, skipping creation."
fi

echo ""
echo "Setup complete! Next steps:"
echo "1. Open .env and paste your DATABASE_URL, GROQ_API_KEY, TELEGRAM_BOT_TOKEN, and LeetCode cookies."
echo "2. Run schema.sql once in your Neon PostgreSQL SQL Editor."
echo "3. Test cookies: source venv/bin/activate && python3 poc_leetcode.py"
echo "4. Start server: source venv/bin/activate && uvicorn main:app --reload"
