-- Finans Agent SQLite şeması. Tutarlar kuruş cinsinden INTEGER (amount_cents).

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS banks (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE,
    detect_signature TEXT
);

CREATE TABLE IF NOT EXISTS cards (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_id      INTEGER NOT NULL REFERENCES banks(id),
    last4        TEXT NOT NULL,
    holder_label TEXT,
    UNIQUE (bank_id, last4)
);

CREATE TABLE IF NOT EXISTS statements (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id                INTEGER NOT NULL REFERENCES cards(id),
    period_start           TEXT NOT NULL,
    period_end             TEXT NOT NULL,
    cut_off_date           TEXT NOT NULL,
    previous_balance_cents INTEGER NOT NULL,
    total_debt_cents       INTEGER NOT NULL,
    min_payment_cents      INTEGER NOT NULL,
    due_date               TEXT NOT NULL,
    file_hash              TEXT UNIQUE,
    verified               INTEGER NOT NULL DEFAULT 0,
    validation_diff_cents  INTEGER,
    strategy               TEXT NOT NULL DEFAULT 'template',
    created_at             TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (card_id, period_start, period_end)
);

CREATE TABLE IF NOT EXISTS transactions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    statement_id      INTEGER NOT NULL REFERENCES statements(id) ON DELETE CASCADE,
    txn_date          TEXT NOT NULL,
    accounting_month  TEXT NOT NULL,
    raw_description   TEXT NOT NULL,
    merchant          TEXT,
    amount_cents      INTEGER NOT NULL,
    currency          TEXT NOT NULL DEFAULT 'TRY',
    txn_type          TEXT NOT NULL CHECK (txn_type IN
                        ('harcama', 'odeme', 'iade', 'ucret', 'faiz', 'nakit_avans', 'borc_yapilandirma')),
    category          TEXT,
    confidence        REAL,
    category_source   TEXT,
    installment_no    INTEGER,
    installment_total INTEGER,
    card_last4        TEXT,  -- ek kart işlemi; NULL → ekstrenin kartı
    bank_category     TEXT,  -- bankanın verdiği kategori başlığı (ipucu)
    refund_of_txn_id  INTEGER REFERENCES transactions(id)
);

CREATE INDEX IF NOT EXISTS ix_txn_month    ON transactions(accounting_month);
CREATE INDEX IF NOT EXISTS ix_txn_merchant ON transactions(merchant);
CREATE INDEX IF NOT EXISTS ix_txn_category ON transactions(category);

CREATE TABLE IF NOT EXISTS categories (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS rules (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    merchant_pattern TEXT NOT NULL UNIQUE,
    category         TEXT NOT NULL,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    source           TEXT NOT NULL DEFAULT 'kullanici'
);

CREATE TABLE IF NOT EXISTS merchant_cache (
    merchant  TEXT PRIMARY KEY,
    category  TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 1
);
