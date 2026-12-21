"""SQL analiz fonksiyonları (doc.md §6.4, §9.3).

Analist agent'ın araçlarıdır. Kurallar:
- Serbest SQL yok: yalnızca bu dosyadaki parametreli fonksiyonlar (BR-07, §3 tasarım kararı).
- Tüm hesaplamalar kodla yapılır; LLM rakam üretmez.
- Her fonksiyon `{"ok": True, "data": ...}` veya `{"ok": False, "error": "..."}` döner.
- Ay parametreleri "YYYY-MM" biçimindedir ve `accounting_month` üzerinden çalışır (BR-04, T-01).
- Harcama = harcama + iade (negatif) + ücret + faiz. Ödeme ve nakit avans harcama değildir (BR-01).
- Tutarlar kuruş (INTEGER) ile toplanır, çıktıda TL olarak 2 haneli float verilir.
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from app.config import get_settings
from app.db.repository import Repository
from app.models import TxnType, add_months  # noqa: F401
from app.tools.merchant import display_name
from app.tools.txn_types import ascii_upper

SPEND_TYPES = ("harcama", "iade", "ucret", "faiz")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

# Abonelik (FR-18, karar 2026-12-13: en az 4 ay; aynı ekstrede birden fazla işlem → abonelik değil)
SUBSCRIPTION_MIN_MONTHS = 4
SUBSCRIPTION_AMOUNT_TOLERANCE = 0.10
SUBSCRIPTION_MIN_GAP_DAYS, SUBSCRIPTION_MAX_GAP_DAYS = 25, 35
# Anomali (FR-19a)
ANOMALY_SIGMA = 3
ANOMALY_MIN_SAMPLES = 5

BASE_FROM = """
    FROM transactions t
    JOIN statements s ON s.id = t.statement_id
    JOIN cards c ON c.id = s.card_id
    JOIN banks b ON b.id = c.bank_id
"""
TXN_COLUMNS = """
    t.id, t.statement_id, t.txn_date, t.accounting_month, t.raw_description, t.merchant, t.amount_cents,
    t.txn_type, t.category, t.installment_no, t.installment_total, COALESCE(t.card_last4, c.last4) AS card, b.name AS bank
"""


class QueryError(ValueError):
    pass


def ok(data: Any) -> dict:
    return {"ok": True, "data": data}


def fail(error: str) -> dict:
    return {"ok": False, "error": error}


def tl(cents: int | None) -> float:
    return round((cents or 0) / 100, 2)


def pct(part: int, whole: int) -> float:
    return round(part * 100 / whole, 1) if whole else 0.0


def change_pct(current: float, previous: float) -> float | None:
    return round((current - previous) * 100 / previous, 1) if previous else None


def _month(value: str, name: str) -> str:
    if not isinstance(value, str) or not MONTH_RE.match(value):
        raise QueryError(f"{name} 'YYYY-MM' biçiminde olmalı (verilen: {value!r})")
    return value


def _range(start: str, end: str) -> tuple[str, str]:
    start, end = _month(start, "start"), _month(end, "end")
    if start > end:
        raise QueryError("start, end'den büyük olamaz")
    return start, end


def _shift(month: str, n: int) -> str:
    y, m = add_months(int(month[:4]), int(month[5:]), n)
    return f"{y:04d}-{m:02d}"


def _txn_dict(row) -> dict:
    return {
        "id": row["id"], "date": row["txn_date"], "month": row["accounting_month"],
        "merchant": display_name(row["merchant"]) if row["merchant"] else None,
        "description": row["raw_description"], "amount": tl(row["amount_cents"]),
        "type": row["txn_type"], "category": row["category"], "card": row["card"], "bank": row["bank"],
        "installment": f"{row['installment_no']}/{row['installment_total']}" if row["installment_no"] else None,
    }


def tool(func):
    """QueryError ve beklenmeyen hataları `{ok: False}` yanıtına çevirir (§9.3 hata yönetimi)."""
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except QueryError as exc:
            return fail(str(exc))
    wrapper.__name__, wrapper.__doc__ = func.__name__, func.__doc__
    return wrapper


class Analytics:
    def __init__(self, repo: Repository) -> None:
        self.repo = repo
        self.conn = repo._conn

    # ------------------------------------------------------------ veri kapsamı
    @tool
    def data_coverage(self) -> dict:
        """Yüklü veri hangi ayları ve kartları kapsıyor? (FR-26: veri yoksa tahmin yapma)"""
        months = [r[0] for r in self.conn.execute(
            f"SELECT DISTINCT t.accounting_month {BASE_FROM} ORDER BY 1")]
        cards = []
        for r in self.conn.execute(
            """SELECT b.name AS bank, c.last4 AS card, MIN(s.period_start) AS first_period,
                      MAX(s.period_end) AS last_period, COUNT(s.id) AS statements,
                      GROUP_CONCAT(DISTINCT substr(s.cut_off_date, 1, 7)) AS months
               FROM statements s JOIN cards c ON c.id = s.card_id JOIN banks b ON b.id = c.bank_id
               GROUP BY c.id ORDER BY b.name"""):
            card = dict(r)
            card["statement_months"] = sorted(card.pop("months").split(","))  # ekstre (kesim) ayları
            cards.append(card)
        return ok({"months": months, "cards": cards})

    def has_data(self, start: str, end: str) -> bool:
        return self.conn.execute(
            f"SELECT 1 {BASE_FROM} WHERE t.accounting_month BETWEEN ? AND ? LIMIT 1", (start, end)
        ).fetchone() is not None

    # ------------------------------------------------------------ FR-15
    @tool
    def spend_by_category(self, start: str, end: str, card: str | None = None) -> dict:
        """Ay aralığında kategori bazında harcama: tutar, yüzde, işlem adedi."""
        start, end = _range(start, end)
        params: list[Any] = [start, end, *SPEND_TYPES]
        card_sql = ""
        if card:
            card_sql, params = " AND COALESCE(t.card_last4, c.last4) = ?", params + [card]
        rows = self.conn.execute(
            f"""SELECT t.category, SUM(t.amount_cents) AS cents,
                       SUM(CASE WHEN t.txn_type != 'iade' THEN 1 ELSE 0 END) AS cnt
                {BASE_FROM}
                WHERE t.accounting_month BETWEEN ? AND ? AND t.txn_type IN (?, ?, ?, ?){card_sql}
                GROUP BY t.category ORDER BY cents DESC""",
            params,
        ).fetchall()
        total = sum(r["cents"] for r in rows)
        return ok({
            "start": start, "end": end, "card": card, "total": tl(total),
            "has_data": self.has_data(start, end),
            "categories": [
                {"category": r["category"], "amount": tl(r["cents"]), "pct": pct(r["cents"], total), "count": r["cnt"]}
                for r in rows
            ],
        })

    # ------------------------------------------------------------ FR-16
    @tool
    def monthly_trend(self, category: str | None = None, months: int = 3, end: str | None = None) -> dict:
        """Son `months` ayın aylık harcaması (kategori verilmezse toplam)."""
        if not isinstance(months, int) or not 1 <= months <= 24:
            raise QueryError("months 1-24 arası tam sayı olmalı")
        end = _month(end, "end") if end else self._last_month()
        if end is None:
            return ok({"category": category, "months": []})
        start = _shift(end, -(months - 1))
        params: list[Any] = [start, end, *SPEND_TYPES]
        cat_sql = ""
        if category:
            cat_sql, params = " AND t.category = ?", params + [category]
        rows = dict(self.conn.execute(
            f"""SELECT t.accounting_month, SUM(t.amount_cents) {BASE_FROM}
                WHERE t.accounting_month BETWEEN ? AND ? AND t.txn_type IN (?, ?, ?, ?){cat_sql}
                GROUP BY t.accounting_month""",
            params,
        ).fetchall())
        series = [{"month": _shift(start, i), "amount": tl(rows.get(_shift(start, i), 0))} for i in range(months)]
        return ok({"category": category, "months": series})

    @tool
    def category_changes(self, month: str) -> dict:
        """FR-16: kategori bazında önceki aya ve önceki 3 ay ortalamasına göre değişim."""
        month = _month(month, "month")
        window = [_shift(month, -i) for i in range(4)]  # month, -1, -2, -3
        rows = self.conn.execute(
            f"""SELECT t.category, t.accounting_month, SUM(t.amount_cents) AS cents {BASE_FROM}
                WHERE t.accounting_month BETWEEN ? AND ? AND t.txn_type IN (?, ?, ?, ?)
                GROUP BY t.category, t.accounting_month""",
            (window[-1], month, *SPEND_TYPES),
        ).fetchall()
        by_cat: dict[str, dict[str, int]] = defaultdict(dict)
        for r in rows:
            by_cat[r["category"]][r["accounting_month"]] = r["cents"]
        prev_months_with_data = [m for m in window[1:] if self.has_data(m, m)]
        result = []
        for category, values in by_cat.items():
            current = tl(values.get(month, 0))
            previous = tl(values.get(window[1], 0)) if window[1] in prev_months_with_data else None
            avg = (round(sum(tl(values.get(m, 0)) for m in prev_months_with_data) / len(prev_months_with_data), 2)
                   if prev_months_with_data else None)
            result.append({
                "category": category, "current": current, "previous": previous,
                "change_pct": change_pct(current, previous) if previous is not None else None,
                "avg_prev_3m": avg,
                "change_vs_avg_pct": change_pct(current, avg) if avg is not None else None,
            })
        result.sort(key=lambda x: x["current"], reverse=True)
        return ok({"month": month, "compared_months": prev_months_with_data, "categories": result})

    # ------------------------------------------------------------ FR-17
    @tool
    def spend_by_card(self, start: str, end: str) -> dict:
        """Kart bazında harcama dağılımı."""
        start, end = _range(start, end)
        rows = self.conn.execute(
            f"""SELECT b.name AS bank, COALESCE(t.card_last4, c.last4) AS card, SUM(t.amount_cents) AS cents, COUNT(*) AS cnt {BASE_FROM}
                WHERE t.accounting_month BETWEEN ? AND ? AND t.txn_type IN (?, ?, ?, ?)
                GROUP BY c.bank_id, card ORDER BY cents DESC""",
            (start, end, *SPEND_TYPES),
        ).fetchall()
        total = sum(r["cents"] for r in rows)
        return ok({"start": start, "end": end, "total": tl(total), "cards": [
            {"bank": r["bank"], "card": r["card"], "amount": tl(r["cents"]), "pct": pct(r["cents"], total),
             "count": r["cnt"]} for r in rows]})

    # ------------------------------------------------------------ merchant / işlem arama
    @tool
    def top_merchants(self, start: str, end: str, n: int = 5) -> dict:
        """En çok harcama yapılan n işyeri."""
        start, end = _range(start, end)
        if not isinstance(n, int) or not 1 <= n <= 50:
            raise QueryError("n 1-50 arası tam sayı olmalı")
        rows = self.conn.execute(
            f"""SELECT t.merchant, t.category, SUM(t.amount_cents) AS cents, COUNT(*) AS cnt {BASE_FROM}
                WHERE t.accounting_month BETWEEN ? AND ? AND t.txn_type IN ('harcama', 'iade')
                  AND t.merchant IS NOT NULL
                GROUP BY t.merchant ORDER BY cents DESC LIMIT ?""",
            (start, end, n),
        ).fetchall()
        return ok({"start": start, "end": end, "merchants": [
            {"merchant": display_name(r["merchant"]), "category": r["category"], "amount": tl(r["cents"]),
             "count": r["cnt"]} for r in rows]})

    @tool
    def find_transactions(self, merchant: str | None = None, category: str | None = None,
                          start: str | None = None, end: str | None = None,
                          min_amount: float | None = None, max_amount: float | None = None,
                          card: str | None = None, txn_type: str | None = None, limit: int = 50) -> dict:
        """Filtrelere uyan işlemler (dayanak işlem listesi, FR-27)."""
        where, params = ["1=1"], []
        if merchant:
            where.append("(instr(t.merchant, ?) > 0 OR instr(upper(t.raw_description), ?) > 0)")
            needle = ascii_upper(merchant)
            params += [needle, needle]
        if category:
            where.append("t.category = ?")
            params.append(category)
        if start:
            where.append("t.accounting_month >= ?")
            params.append(_month(start, "start"))
        if end:
            where.append("t.accounting_month <= ?")
            params.append(_month(end, "end"))
        if min_amount is not None:
            where.append("t.amount_cents >= ?")
            params.append(int(Decimal(str(min_amount)) * 100))
        if max_amount is not None:
            where.append("t.amount_cents <= ?")
            params.append(int(Decimal(str(max_amount)) * 100))
        if card:
            where.append("COALESCE(t.card_last4, c.last4) = ?")
            params.append(card)
        if txn_type:
            if txn_type not in {t.value for t in TxnType}:
                raise QueryError(f"geçersiz txn_type: {txn_type}")
            where.append("t.txn_type = ?")
            params.append(txn_type)
        if not isinstance(limit, int) or not 1 <= limit <= 200:
            raise QueryError("limit 1-200 arası olmalı")
        rows = self.conn.execute(
            f"SELECT {TXN_COLUMNS} {BASE_FROM} WHERE {' AND '.join(where)} ORDER BY t.txn_date, t.id LIMIT ?",
            params + [limit],
        ).fetchall()
        txns = [_txn_dict(r) for r in rows]
        return ok({"count": len(txns), "total": round(sum(t["amount"] for t in txns), 2), "transactions": txns})

    # ------------------------------------------------------------ FR-18
    @tool
    def find_subscriptions(self, month: str | None = None) -> dict:
        """Düzenli tekrar eden ödemeler ve farklı kartlardan çekilen mükerrer abonelikler.

        Her abonelik ay ay tahsilatlarını (`charges`) içerir. `month` ('YYYY-MM', ekstre ayı) verilirse yalnızca o
        ay tahsilatı olan abonelikler döner; her birinde o ayın tutarı (`amount_in_month`) ve o ayın toplamı
        (`month_total`) kodla hesaplanır.

        Kriter (merchant + kart bazında): taksitsiz harcama, en az 4 farklı ay, her ekstrede ve her
        ayda en fazla 1 işlem, tutarlar medyanın ±%10'u içinde, ardışık işlemler arası 25–35 gün.
        """
        if month is not None:
            _month(month, "month")
        rows = self.conn.execute(
            f"""SELECT {TXN_COLUMNS} {BASE_FROM}
                WHERE t.txn_type = 'harcama' AND t.installment_no IS NULL AND t.merchant IS NOT NULL
                ORDER BY t.txn_date""").fetchall()
        groups: dict[tuple[str, str], list] = defaultdict(list)
        for r in rows:
            groups[(r["merchant"], r["card"])].append(r)

        subscriptions = []
        for (merchant, card), txns in groups.items():
            months = [t["accounting_month"] for t in txns]
            statements = [t["statement_id"] for t in txns]
            if len(set(months)) < SUBSCRIPTION_MIN_MONTHS:
                continue
            if len(months) != len(set(months)) or len(statements) != len(set(statements)):
                continue  # aynı ay/ekstrede birden fazla işlem → düzenli abonelik değil
            amounts = [t["amount_cents"] for t in txns]
            median = statistics.median(amounts)
            if any(abs(a - median) > median * SUBSCRIPTION_AMOUNT_TOLERANCE for a in amounts):
                continue
            dates = [date.fromisoformat(t["txn_date"]) for t in txns]
            gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
            if not all(SUBSCRIPTION_MIN_GAP_DAYS <= g <= SUBSCRIPTION_MAX_GAP_DAYS for g in gaps):
                continue
            subscriptions.append({
                "merchant": display_name(merchant), "merchant_key": merchant, "card": card,
                "bank": txns[0]["bank"], "category": txns[-1]["category"],
                "monthly_amount": tl(amounts[-1]), "months": sorted(set(months)),
                "last_date": txns[-1]["txn_date"], "txn_ids": [t["id"] for t in txns],
                "charges": [{"month": t["accounting_month"], "date": t["txn_date"], "amount": tl(t["amount_cents"]),
                             "txn_id": t["id"]} for t in txns],
            })

        by_merchant: dict[str, list[dict]] = defaultdict(list)
        for sub in subscriptions:
            by_merchant[sub["merchant_key"]].append(sub)
        duplicates = [
            {"merchant": subs[0]["merchant"], "cards": sorted(s["card"] for s in subs),
             "monthly_total": round(sum(s["monthly_amount"] for s in subs), 2),
             "extra_monthly_cost": round(sum(s["monthly_amount"] for s in subs) - min(s["monthly_amount"] for s in subs), 2)}
            for subs in by_merchant.values() if len({s["card"] for s in subs}) > 1
        ]
        subscriptions.sort(key=lambda s: s["monthly_amount"], reverse=True)
        if month is not None:
            in_month = []
            for sub in subscriptions:
                charge = next((c for c in sub["charges"] if c["month"] == month), None)
                if charge:
                    in_month.append({**sub, "amount_in_month": charge["amount"], "date_in_month": charge["date"]})
            return ok({
                "month": month,
                "subscriptions": in_month,
                "duplicates": [d for d in duplicates if any(s["merchant"] == d["merchant"] for s in in_month)],
                "month_total": round(sum(s["amount_in_month"] for s in in_month), 2),
                "note": "month_total: bu ekstre ayında aboneliklere ödenen toplam (kodla hesaplandı).",
            })
        return ok({
            "subscriptions": subscriptions,
            "duplicates": duplicates,
            "monthly_total": round(sum(s["monthly_amount"] for s in subscriptions), 2),
        })

    # ------------------------------------------------------------ FR-19
    @tool
    def find_anomalies(self, start: str, end: str) -> dict:
        """Aralıktaki anormal işlemler.

        (a) kategori ortalamasının 3σ üzerinde (o işlem hariç, en az 5 örnek, taksitsiz),
        (b) ilk kez görülen merchant'ta eşik (ANOMALY_NEW_MERCHANT_THRESHOLD) ve üzeri tutar
            (verinin ilk ayındaki işlemler hariç: o ay her merchant 'yeni'dir),
        (c) aynı gün, aynı merchant, aynı tutarda birden fazla işlem.
        Taksit satırları (b) ve (c) dışında tutulur (aynı plan her ay aynı tarih ve tutarla görünür).
        """
        start, end = _range(start, end)
        threshold = int(get_settings().anomaly_new_merchant_threshold * 100)
        rows = self.conn.execute(
            f"""SELECT {TXN_COLUMNS} {BASE_FROM}
                WHERE t.txn_type = 'harcama' AND t.merchant IS NOT NULL ORDER BY t.txn_date, t.id""").fetchall()
        if not rows:
            return ok({"start": start, "end": end, "anomalies": []})
        first_month = min(r["accounting_month"] for r in rows)
        found: dict[int, dict] = {}

        def flag(r, kind: str, reason: str) -> None:
            entry = found.setdefault(r["id"], {**_txn_dict(r), "types": [], "reasons": []})
            entry["types"].append(kind)
            entry["reasons"].append(reason)

        in_range = [r for r in rows if start <= r["accounting_month"] <= end]
        # Taksit satırları her ay aynı tarih/tutarla tekrar eder: (b) ve (c) için anlamsız
        in_range_cash = [r for r in in_range if r["installment_no"] is None]

        # (a) kategori istatistiği
        by_cat: dict[str, list] = defaultdict(list)
        for r in rows:
            if r["installment_no"] is None and r["category"]:
                by_cat[r["category"]].append(r)
        for r in in_range:
            if r["installment_no"] is not None or not r["category"]:
                continue
            others = [o["amount_cents"] for o in by_cat[r["category"]] if o["id"] != r["id"]]
            if len(others) < ANOMALY_MIN_SAMPLES:
                continue
            mean, sd = statistics.mean(others), statistics.pstdev(others)
            if sd and r["amount_cents"] > mean + ANOMALY_SIGMA * sd:
                flag(r, "high_amount",
                     f"{r['category']} ortalaması {tl(int(mean)):.2f} TL; bu işlem ortalamanın "
                     f"{(r['amount_cents'] - mean) / sd:.1f} standart sapma üzerinde")

        # (b) yeni merchant + yüksek tutar
        first_seen: dict[str, int] = {}
        for r in rows:
            first_seen.setdefault(r["merchant"], r["id"])
        for r in in_range_cash:
            if (first_seen[r["merchant"]] == r["id"] and r["accounting_month"] != first_month
                    and r["amount_cents"] >= threshold):
                flag(r, "new_merchant_high_amount",
                     f"İlk kez görülen işyeri ve tutar {tl(threshold):.0f} TL eşiğinin üzerinde")

        # (c) aynı gün mükerrer
        dup: dict[tuple, list] = defaultdict(list)
        for r in in_range_cash:
            dup[(r["txn_date"], r["merchant"], r["amount_cents"])].append(r)
        for group in dup.values():
            if len(group) > 1:
                for r in group[1:]:
                    flag(r, "duplicate", f"Aynı gün aynı işyerinde aynı tutarda {len(group)} işlem")

        anomalies = sorted(found.values(), key=lambda a: (a["date"], a["id"]))
        return ok({"start": start, "end": end, "anomalies": anomalies})

    # ------------------------------------------------------------ FR-20
    @tool
    def installment_load(self, months_ahead: int = 6) -> dict:
        """Henüz ekstrede görünmemiş kalan taksitler, gelecek ekstre aylarına göre (BR-04: ekstre ayı).

        Her taksit planı (kart + merchant + alışveriş tarihi + taksit sayısı) için görülen en büyük taksit
        numarası ve o taksitin ekstre ayı alınır; sonraki her taksit bir sonraki ekstre ayına düşer.
        `months_ahead`: son veri ayından itibaren ufuk.
        """
        if not isinstance(months_ahead, int) or not 1 <= months_ahead <= 36:
            raise QueryError("months_ahead 1-36 arası tam sayı olmalı")
        last = self._last_month()
        if last is None:
            return ok({"months": [], "plans": [], "total": 0.0})
        horizon = _shift(last, months_ahead)
        rows = self.conn.execute(
            f"""SELECT t.merchant, COALESCE(t.card_last4, c.last4) AS card, b.name AS bank, t.txn_date,
                       t.installment_total, MAX(t.installment_no) AS last_no, MAX(t.accounting_month) AS last_month,
                       MAX(t.amount_cents) AS cents {BASE_FROM}
                WHERE t.installment_no IS NOT NULL AND t.txn_type = 'harcama'
                GROUP BY c.bank_id, card, t.merchant, t.txn_date, t.installment_total""").fetchall()
        per_month: dict[str, int] = defaultdict(int)
        plans = []
        for r in rows:
            remaining = list(range(r["last_no"] + 1, r["installment_total"] + 1))
            schedule = []
            for k in remaining:
                month = _shift(r["last_month"], k - r["last_no"])
                if month <= horizon:
                    per_month[month] += r["cents"]
                    schedule.append({"month": month, "installment": f"{k}/{r['installment_total']}"})
            plans.append({
                "merchant": display_name(r["merchant"]), "card": r["card"], "bank": r["bank"],
                "purchase_date": r["txn_date"], "monthly_amount": tl(r["cents"]),
                "total_amount": tl(r["cents"] * r["installment_total"]),
                "paid": f"{r['last_no']}/{r['installment_total']}", "remaining_count": len(remaining),
                "remaining_amount": tl(r["cents"] * len(remaining)), "schedule": schedule,
            })
        months = [{"month": m, "amount": tl(c)} for m, c in sorted(per_month.items())]
        return ok({"as_of": last, "months": months, "total": tl(sum(per_month.values())),
                   "plans": sorted(plans, key=lambda p: p["purchase_date"])})

    # ------------------------------------------------------------ FR-21
    @tool
    def card_fees(self, start: str, end: str) -> dict:
        """Kart bazında maliyetler: yıllık ücret/aidat, faiz, nakit avans ücreti, vergi (BSMV/KKDF)."""
        start, end = _range(start, end)
        rows = self.conn.execute(
            f"""SELECT {TXN_COLUMNS} {BASE_FROM}
                WHERE t.accounting_month BETWEEN ? AND ? AND t.txn_type IN ('ucret', 'faiz')
                ORDER BY t.txn_date""",
            (start, end),
        ).fetchall()
        cards: dict[str, dict] = {}
        for r in rows:
            entry = cards.setdefault(r["card"], {
                "bank": r["bank"], "card": r["card"], "annual_fee": 0, "interest": 0,
                "cash_advance_fee": 0, "tax": 0, "other": 0, "items": []})
            desc = ascii_upper(r["raw_description"])
            if r["txn_type"] == "faiz":
                key = "interest"
            elif "BSMV" in desc or "KKDF" in desc:
                key = "tax"
            elif "NAKIT AVANS" in desc:
                key = "cash_advance_fee"
            elif "KART UCRET" in desc or "AIDAT" in desc or "UYELIK" in desc:
                key = "annual_fee"
            else:
                key = "other"
            entry[key] += r["amount_cents"]
            entry["items"].append(_txn_dict(r))
        result = []
        for entry in cards.values():
            total = sum(entry[k] for k in ("annual_fee", "interest", "cash_advance_fee", "tax", "other"))
            result.append({**{k: tl(v) if isinstance(v, int) else v for k, v in entry.items()}, "total": tl(total)})
        result.sort(key=lambda e: e["total"], reverse=True)
        return ok({"start": start, "end": end, "cards": result,
                   "total": round(sum(e["total"] for e in result), 2)})

    # ------------------------------------------------------------ yardımcı
    def _last_month(self) -> str | None:
        row = self.conn.execute(f"SELECT MAX(t.accounting_month) {BASE_FROM} WHERE t.installment_no IS NULL").fetchone()
        return row[0] if row else None
