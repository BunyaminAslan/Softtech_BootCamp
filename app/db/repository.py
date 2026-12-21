"""SQLite erişim katmanı. Agent'lar doğrudan SQL yazmaz; bu modülü kullanır."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from app.models import Category, ParsedStatement, accounting_month

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def to_cents(amount: Decimal) -> int:
    return int((amount * 100).to_integral_value())


def from_cents(cents: int) -> Decimal:
    return Decimal(cents) / 100


class DuplicateStatementError(Exception):
    """Aynı ekstre daha önce yüklenmiş (FR-06)."""


class Repository:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # Agent araçları (LangGraph ToolNode) thread havuzunda çalışır → bağlantı thread'ler arası paylaşılır.
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self.init_schema()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def init_schema(self) -> None:
        self._migrate()
        self._conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        self._conn.executemany(
            "INSERT OR IGNORE INTO categories(name) VALUES (?)",
            [(c.value,) for c in Category],
        )
        self._conn.commit()

    def _migrate(self) -> None:
        """Eski veritabanlarını güncel şemaya taşır (yeni işlem tipi + işlem bazında kart)."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'transactions'").fetchone()
        required = ("borc_yapilandirma", "card_last4", "bank_category")
        if row is None or all(r in row[0] for r in required):
            return
        old_cols = [r[1] for r in self._conn.execute("PRAGMA table_info(transactions)")]
        self._conn.execute("PRAGMA foreign_keys = OFF")
        self._conn.execute("ALTER TABLE transactions RENAME TO transactions_old")
        self._conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        self._conn.execute("PRAGMA foreign_keys = OFF")  # şema betiği açtı; kopyalama sırasında kapalı kalsın
        cols = ", ".join(old_cols)
        self._conn.execute(f"INSERT INTO transactions({cols}) SELECT {cols} FROM transactions_old")
        self._conn.execute("DROP TABLE transactions_old")
        self._conn.commit()
        self._conn.execute("PRAGMA foreign_keys = ON")

    # ---- Banka / kart -------------------------------------------------
    def _get_or_create_card(self, bank: str, last4: str) -> int:
        self._conn.execute("INSERT OR IGNORE INTO banks(name) VALUES (?)", (bank,))
        bank_id = self._conn.execute("SELECT id FROM banks WHERE name = ?", (bank,)).fetchone()[0]
        self._conn.execute(
            "INSERT OR IGNORE INTO cards(bank_id, last4) VALUES (?, ?)", (bank_id, last4)
        )
        return self._conn.execute(
            "SELECT id FROM cards WHERE bank_id = ? AND last4 = ?", (bank_id, last4)
        ).fetchone()[0]

    # ---- Ekstre -------------------------------------------------------
    def find_duplicate(self, parsed: ParsedStatement) -> int | None:
        """Aynı dosya hash'i veya aynı banka + kart + dönem varsa ekstre id'si döner."""
        st = parsed.statement
        row = self._conn.execute(
            """
            SELECT s.id FROM statements s
            JOIN cards c ON c.id = s.card_id
            JOIN banks b ON b.id = c.bank_id
            WHERE (s.file_hash IS NOT NULL AND s.file_hash = ?)
               OR (b.name = ? AND c.last4 = ? AND s.period_start = ? AND s.period_end = ?)
            """,
            (st.file_hash, st.bank, st.card_last4, st.period_start.isoformat(), st.period_end.isoformat()),
        ).fetchone()
        return row[0] if row else None

    def save_statement(self, parsed: ParsedStatement) -> int:
        """Ekstreyi ve işlemlerini kaydeder, ekstre id'sini döner."""
        if self.find_duplicate(parsed) is not None:
            raise DuplicateStatementError(parsed.statement.file_hash or "")
        st = parsed.statement
        val = parsed.validation
        with self.transaction() as conn:
            card_id = self._get_or_create_card(st.bank, st.card_last4)
            cur = conn.execute(
                """
                INSERT INTO statements(card_id, period_start, period_end, cut_off_date,
                    previous_balance_cents, total_debt_cents, min_payment_cents, due_date,
                    file_hash, verified, validation_diff_cents, strategy)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card_id, st.period_start.isoformat(), st.period_end.isoformat(),
                    st.cut_off_date.isoformat(), to_cents(st.previous_balance),
                    to_cents(st.total_debt), to_cents(st.min_payment), st.due_date.isoformat(),
                    st.file_hash, int(parsed.verified),
                    to_cents(val.difference) if val else None, parsed.strategy,
                ),
            )
            statement_id = cur.lastrowid
            conn.executemany(
                """
                INSERT INTO transactions(statement_id, txn_date, accounting_month,
                    raw_description, merchant, amount_cents, currency, txn_type, category,
                    confidence, category_source, installment_no, installment_total, card_last4, bank_category)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        statement_id, t.txn_date.isoformat(),
                        t.accounting_month or accounting_month(t, st),
                        t.raw_description, t.merchant, to_cents(t.amount), t.currency,
                        t.txn_type.value, t.category.value if t.category else None,
                        t.confidence, t.category_source.value if t.category_source else None,
                        t.installment_no, t.installment_total,
                        t.card_last4 if t.card_last4 != st.card_last4 else None,
                        t.bank_category,
                    )
                    for t in parsed.transactions
                ],
            )
        return statement_id

    def count_transactions(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]

    def list_statements(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            """
            SELECT s.*, b.name AS bank, c.last4 FROM statements s
            JOIN cards c ON c.id = s.card_id JOIN banks b ON b.id = c.bank_id
            ORDER BY s.period_end, b.name
            """
        ).fetchall()

    # ---- Kurallar (FR-12, FR-29) --------------------------------------
    def find_rule(self, merchant: str) -> sqlite3.Row | None:
        """Merchant'a uyan en uzun kural (kalıp merchant içinde geçiyorsa eşleşir)."""
        return self._conn.execute(
            """
            SELECT * FROM rules WHERE instr(?, merchant_pattern) > 0
            ORDER BY LENGTH(merchant_pattern) DESC LIMIT 1
            """,
            (merchant,),
        ).fetchone()

    def save_rule(self, merchant_pattern: str, category: str, source: str = "kullanici") -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO rules(merchant_pattern, category, source) VALUES (?, ?, ?)
                ON CONFLICT(merchant_pattern) DO UPDATE SET category = excluded.category,
                    source = excluded.source, created_at = datetime('now')
                """,
                (merchant_pattern, category, source),
            )

    def list_rules(self) -> list[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM rules ORDER BY merchant_pattern").fetchall()

    def delete_rule(self, rule_id: int) -> bool:
        with self.transaction() as conn:
            return conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,)).rowcount > 0

    # ---- Merchant önbelleği -------------------------------------------
    def get_cached_category(self, merchant: str) -> str | None:
        row = self._conn.execute(
            "SELECT category FROM merchant_cache WHERE merchant = ?", (merchant,)
        ).fetchone()
        if row:
            with self.transaction() as conn:
                conn.execute(
                    "UPDATE merchant_cache SET hit_count = hit_count + 1 WHERE merchant = ?", (merchant,)
                )
        return row[0] if row else None

    def cache_category(self, merchant: str, category: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO merchant_cache(merchant, category) VALUES (?, ?)
                ON CONFLICT(merchant) DO UPDATE SET category = excluded.category
                """,
                (merchant, category),
            )

    def get_rule(self, rule_id: int) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()

    def update_rule_category(self, rule_id: int, category: str) -> bool:
        with self.transaction() as conn:
            return conn.execute(
                "UPDATE rules SET category = ?, created_at = datetime('now') WHERE id = ?", (category, rule_id)
            ).rowcount > 0

    def count_rule_matches(self, merchant_pattern: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE merchant IS NOT NULL AND instr(merchant, ?) > 0",
            (merchant_pattern,),
        ).fetchone()[0]

    def transactions_for_index(self) -> list[sqlite3.Row]:
        """RAG indeksi için tüm işlemler (banka/kart bilgisiyle)."""
        return self._conn.execute(
            """
            SELECT t.id, t.txn_date, t.accounting_month, t.raw_description, t.merchant, t.amount_cents,
                   t.txn_type, t.category, t.installment_no, t.installment_total,
                   COALESCE(t.card_last4, c.last4) AS card, b.name AS bank
            FROM transactions t JOIN statements s ON s.id = t.statement_id
            JOIN cards c ON c.id = s.card_id JOIN banks b ON b.id = c.bank_id
            ORDER BY t.id
            """
        ).fetchall()

    def transactions_matching(self, merchant_pattern: str) -> list[sqlite3.Row]:
        """Kalıba uyan, kategorize edilebilir işlemler (yeniden kategorizasyon için)."""
        return self._conn.execute(
            """
            SELECT merchant, txn_date, raw_description, amount_cents, bank_category FROM transactions
            WHERE merchant IS NOT NULL AND instr(merchant, ?) > 0 AND txn_type IN ('harcama', 'iade')
            ORDER BY txn_date
            """,
            (merchant_pattern,),
        ).fetchall()

    def update_merchant_category(self, merchant: str, category: str, confidence: float, source: str) -> int:
        with self.transaction() as conn:
            return conn.execute(
                """
                UPDATE transactions SET category = ?, confidence = ?, category_source = ?
                WHERE merchant = ? AND txn_type IN ('harcama', 'iade')
                """,
                (category, confidence, source, merchant),
            ).rowcount
