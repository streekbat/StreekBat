CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    email VARCHAR(255) UNIQUE NOT NULL,
    leetcode_username VARCHAR(100),
    telegram_chat_id BIGINT UNIQUE,
    enc_session TEXT NOT NULL,
    enc_csrf TEXT NOT NULL,
    preferred_lang VARCHAR(30) DEFAULT 'python3',
    evening_slot VARCHAR(5) NOT NULL DEFAULT '22:00',
    style_notes TEXT DEFAULT 'short variable names like mp, res, ans; zero comments; clean concise loops',
    auto_fallback_consent BOOLEAN DEFAULT TRUE,
    vacation_until DATE,
    session_valid BOOLEAN DEFAULT TRUE,
    expiry_alert_stage SMALLINT NOT NULL DEFAULT 0,
    session_synced_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_leetcode_username_lower
ON users (LOWER(leetcode_username))
WHERE leetcode_username IS NOT NULL AND leetcode_username <> '';

CREATE TABLE IF NOT EXISTS daily_runs (
    id SERIAL PRIMARY KEY,
    user_id INT REFERENCES users(id) ON DELETE CASCADE,
    run_date DATE NOT NULL,
    problem_slug VARCHAR(255),
    problem_title VARCHAR(255),
    status VARCHAR(40) DEFAULT 'PENDING',
    reason TEXT,
    submitted_code TEXT,
    submitted_lang VARCHAR(30),
    verdict VARCHAR(50),
    runtime VARCHAR(50),
    memory VARCHAR(50),
    emailed_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(user_id, run_date)
);

CREATE TABLE IF NOT EXISTS usage_metrics (
    metric_date DATE NOT NULL,
    metric_key VARCHAR(64) NOT NULL,
    metric_value BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (metric_date, metric_key)
);

CREATE TABLE IF NOT EXISTS daily_potd (
    run_date DATE PRIMARY KEY,
    question_id TEXT NOT NULL,
    question_frontend_id TEXT,
    problem_slug TEXT NOT NULL,
    problem_title TEXT NOT NULL,
    difficulty TEXT,
    content TEXT,
    example_testcases TEXT,
    snippets JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS daily_potd_solutions (
    run_date DATE NOT NULL REFERENCES daily_potd(run_date) ON DELETE CASCADE,
    lang TEXT NOT NULL,
    base_code TEXT NOT NULL,
    verified BOOLEAN NOT NULL DEFAULT FALSE,
    verdict TEXT,
    source TEXT NOT NULL DEFAULT 'llm_factory',
    review_summary TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_date, lang)
);
