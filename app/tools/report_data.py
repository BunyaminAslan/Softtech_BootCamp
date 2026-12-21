"""Aylık rapor verisi (FR-22) ve tasarruf fırsatları (FR-23) — tamamen kodla hesaplanır.

Danışman agent bu yapıyı girdi olarak alır; kendisi rakam hesaplamaz (BR-07). Yıllık tasarruf
gibi türetilmiş rakamlar da burada hesaplanıp hazır verilir.
"""

from __future__ import annotations

from typing import Any

from app.tools.numbers import fmt_pct, fmt_tl
from app.tools.sql_queries import Analytics, _shift

# Kategori artışı fırsatı için eşikler
INCREASE_MIN_PCT = 30.0
INCREASE_MIN_TL = 500.0


class NoDataError(Exception):
    """Seçilen ay için ekstre verisi yok (doc §12.3)."""


def _d(result: dict) -> Any:
    if not result["ok"]:
        raise ValueError(result["error"])
    return result["data"]


def build_report_data(analytics: Analytics, month: str) -> dict:
    if not analytics.has_data(month, month):
        raise NoDataError(f"{month} için ekstre yok.")

    categories = _d(analytics.spend_by_category(month, month))
    previous_month = _shift(month, -1)
    prev = _d(analytics.spend_by_category(previous_month, previous_month))
    changes = _d(analytics.category_changes(month))
    cards = _d(analytics.spend_by_card(month, month))
    subs = _d(analytics.find_subscriptions())
    anomalies = _d(analytics.find_anomalies(month, month))
    installments = _d(analytics.installment_load(months_ahead=6))
    fees = _d(analytics.card_fees(month, month))
    top = _d(analytics.top_merchants(month, month, 5))
    coverage = _d(analytics.data_coverage())

    total, prev_total = categories["total"], prev["total"] if prev["has_data"] else None
    data = {
        "month": month,
        "summary": {
            "total_spend": total,
            "previous_month": previous_month if prev_total is not None else None,
            "previous_total": prev_total,
            "change_pct": round((total - prev_total) * 100 / prev_total, 1) if prev_total else None,
            "transaction_count": sum(c["count"] for c in categories["categories"]),
        },
        "coverage_notes": _coverage_notes(coverage, month),
        "categories": categories["categories"],
        "category_changes": changes["categories"],
        "compared_months": changes["compared_months"],
        "cards": cards["cards"],
        "top_merchants": top["merchants"],
        "subscriptions": [
            {k: s[k] for k in ("merchant", "card", "bank", "category", "monthly_amount", "months")}
            for s in subs["subscriptions"]
        ],
        "subscription_monthly_total": subs["monthly_total"],
        "duplicate_subscriptions": subs["duplicates"],
        "anomalies": [
            {k: a[k] for k in ("id", "date", "merchant", "amount", "card", "category", "types", "reasons")}
            for a in anomalies["anomalies"]
        ],
        "installments": {
            "months": installments["months"], "total": installments["total"],
            "plans": [{k: p[k] for k in ("merchant", "card", "monthly_amount", "paid", "remaining_count",
                                         "remaining_amount")} for p in installments["plans"] if p["remaining_count"]],
        },
        "card_fees": [{k: c[k] for k in ("bank", "card", "annual_fee", "interest", "cash_advance_fee", "tax", "total")}
                      for c in fees["cards"]],
        "card_fees_total": fees["total"],
    }
    restructure = _d(analytics.find_transactions(txn_type="borc_yapilandirma", start=month, end=month, limit=200))
    data["debt_restructuring"] = [
        {k: t[k] for k in ("date", "description", "amount", "card", "bank", "installment")}
        for t in restructure["transactions"]
    ]
    data["debt_restructuring_total"] = restructure["total"]
    data["savings_opportunities"] = savings_opportunities(data, subs, anomalies)
    return data


def _coverage_notes(coverage: dict, month: str) -> list[str]:
    """Daha önce ekstresi yüklenmiş ama bu ayın ekstresi olmayan kartlar için not (veri eksik olabilir)."""
    notes = []
    for c in coverage["cards"]:
        if c["statement_months"][0] <= month and month not in c["statement_months"]:
            notes.append(f"{c['bank']} *{c['card']}: {month} ekstresi yüklenmemiş; bu kartın harcamaları rapora dahil değil.")
    return notes


def savings_opportunities(data: dict, subs: dict, anomalies: dict) -> list[dict]:
    """Veriye dayalı, rakamları kodla hesaplanmış tasarruf fırsatları. Her biri dayanağını taşır."""
    ops: list[dict] = []

    for dup in subs["duplicates"]:
        ops.append({
            "id": f"mukerrer_{dup['merchant']}",
            "type": "mukerrer_abonelik",
            "facts": {
                "merchant": dup["merchant"], "cards": ", ".join(f"*{c}" for c in dup["cards"]),
                "monthly_extra": fmt_tl(dup["extra_monthly_cost"]),
                "yearly_saving": fmt_tl(round(dup["extra_monthly_cost"] * 12, 2)),
            },
            "basis": f"{dup['merchant']} aboneliği {len(dup['cards'])} farklı karttan çekiliyor",
        })

    digital = [s for s in subs["subscriptions"] if s["category"] == "Abonelik & Dijital"]
    if len(digital) >= 2:
        monthly = round(sum(s["monthly_amount"] for s in digital), 2)
        cheapest = min(digital, key=lambda s: s["monthly_amount"])
        ops.append({
            "id": "dijital_abonelikler",
            "type": "abonelik_gozden_gecir",
            "facts": {
                "count": len(digital),
                "list": ", ".join(f"{s['merchant']} (*{s['card']}) {fmt_tl(s['monthly_amount'])}" for s in digital),
                "monthly_total": fmt_tl(monthly), "yearly_total": fmt_tl(round(monthly * 12, 2)),
                "cancel_cheapest_yearly": fmt_tl(round(cheapest["monthly_amount"] * 12, 2)),
                "cheapest": cheapest["merchant"],
            },
            "basis": "abonelik tespiti (FR-18)",
        })

    for c in data["category_changes"]:
        avg, cur = c["avg_prev_3m"], c["current"]
        if (avg and c["change_vs_avg_pct"] is not None and c["change_vs_avg_pct"] >= INCREASE_MIN_PCT
                and cur - avg >= INCREASE_MIN_TL and c["category"] != "Kart Maliyetleri"):
            ops.append({
                "id": f"artis_{c['category']}",
                "type": "kategori_artisi",
                "facts": {
                    "category": c["category"], "current": fmt_tl(cur), "average": fmt_tl(avg),
                    "difference": fmt_tl(round(cur - avg, 2)), "change_vs_avg": fmt_pct(c["change_vs_avg_pct"]),
                    "months_compared": ", ".join(data["compared_months"]),
                },
                "basis": "kategori değişimi (FR-16)",
            })

    for fee in data["card_fees"]:
        if fee["annual_fee"]:
            ops.append({
                "id": f"aidat_{fee['card']}",
                "type": "kart_aidati",
                "facts": {"bank": fee["bank"], "card": f"*{fee['card']}", "annual_fee": fmt_tl(fee["annual_fee"])},
                "basis": "kart maliyetleri (FR-21)",
            })
        interest_like = round(fee["interest"] + fee["tax"], 2)
        if interest_like:
            ops.append({
                "id": f"faiz_{fee['card']}",
                "type": "faiz_ve_vergi",
                "facts": {"bank": fee["bank"], "card": f"*{fee['card']}", "interest": fmt_tl(fee["interest"]),
                          "tax": fmt_tl(fee["tax"]), "total": fmt_tl(interest_like)},
                "basis": "kart maliyetleri (FR-21): gecikme/eksik ödeme faizi",
            })
        if fee["cash_advance_fee"]:
            ops.append({
                "id": f"avans_{fee['card']}",
                "type": "nakit_avans_ucreti",
                "facts": {"bank": fee["bank"], "card": f"*{fee['card']}", "fee": fmt_tl(fee["cash_advance_fee"])},
                "basis": "kart maliyetleri (FR-21)",
            })

    for a in anomalies["anomalies"]:
        ops.append({
            "id": f"anomali_{a['id']}",
            "type": "anormal_islem",
            "facts": {"date": a["date"], "merchant": a["merchant"], "amount": fmt_tl(a["amount"]),
                      "card": f"*{a['card']}", "reason": "; ".join(a["reasons"])},
            "basis": f"anomali tespiti (FR-19), işlem #{a['id']}",
        })
    return ops
