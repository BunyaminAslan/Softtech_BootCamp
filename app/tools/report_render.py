"""Aylık raporu Markdown'a çevirir (FR-22, FR-24). Tablolar ve rakamlar kodla basılır;
LLM'den yalnızca yorum ve öneri metni gelir (post-check'ten geçmiş olarak)."""

from __future__ import annotations

from app.agents.advisor import AdvisorResult
from app.tools.numbers import fmt_pct, fmt_tl

BAR_WIDTH = 20
TYPE_LABELS = {
    "high_amount": "kategori ortalamasının çok üzerinde",
    "new_merchant_high_amount": "ilk kez görülen işyerinde yüksek tutar",
    "duplicate": "aynı gün mükerrer işlem",
}


def bar(pct: float) -> str:
    n = max(0, round(pct / 100 * BAR_WIDTH))
    return "█" * n + "░" * (BAR_WIDTH - n)


def _table(headers: list[str], rows: list[list[str]], align: list[str] | None = None) -> str:
    align = align or ["l"] * len(headers)
    sep = ["---:" if a == "r" else "---" for a in align]
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(sep) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


def render_markdown(data: dict, advice: AdvisorResult | None, advice_error: str | None = None) -> str:
    s = data["summary"]
    out: list[str] = [f"# Aylık Harcama Raporu — {data['month']}", ""]

    # Özet
    out += ["## Özet", ""]
    out.append(f"- **Toplam harcama:** {fmt_tl(s['total_spend'])} ({s['transaction_count']} işlem)")
    if s["previous_total"] is not None:
        out.append(f"- **Önceki ay ({s['previous_month']}):** {fmt_tl(s['previous_total'])} → değişim {fmt_pct(s['change_pct'])}")
    out.append(f"- **Aktif abonelikler:** aylık {fmt_tl(data['subscription_monthly_total'])}")
    out.append(f"- **Kalan taksit yükü:** {fmt_tl(data['installments']['total'])}")
    out.append(f"- **Kart maliyetleri (bu ay):** {fmt_tl(data['card_fees_total'])}")
    if data.get("debt_restructuring_total"):
        out.append(f"- **Borç yapılandırma anaparası (harcama değil):** {fmt_tl(data['debt_restructuring_total'])}")
    for note in data["coverage_notes"]:
        out.append(f"- ⚠️ {note}")
    if advice:
        out += ["", advice.summary]
    out.append("")

    # Kategori dağılımı
    out += ["## Kategori Dağılımı", "",
            _table(["Kategori", "Tutar", "Pay", "İşlem", "Grafik"],
                   [[c["category"] or "Kategorisiz", fmt_tl(c["amount"]), fmt_pct(c["pct"]), str(c["count"]), f"`{bar(c['pct'])}`"]
                    for c in data["categories"]], ["l", "r", "r", "r", "l"]), ""]

    # Değişim
    if data["compared_months"]:
        out += ["## Önceki Aylara Göre Değişim", "",
                _table(["Kategori", "Bu ay", "Önceki ay", "Değişim", f"Ort. ({len(data['compared_months'])} ay)", "Ort.'ya göre"],
                       [[c["category"] or "Kategorisiz", fmt_tl(c["current"]), fmt_tl(c["previous"]), fmt_pct(c["change_pct"]),
                         fmt_tl(c["avg_prev_3m"]), fmt_pct(c["change_vs_avg_pct"])] for c in data["category_changes"]],
                       ["l", "r", "r", "r", "r", "r"]), ""]

    # Kartlar
    out += ["## Kart Dağılımı", "",
            _table(["Banka", "Kart", "Tutar", "Pay", "İşlem"],
                   [[c["bank"], f"*{c['card']}", fmt_tl(c["amount"]), fmt_pct(c["pct"]), str(c["count"])]
                    for c in data["cards"]], ["l", "l", "r", "r", "r"]), ""]

    # En çok harcanan işyerleri
    if data["top_merchants"]:
        out += ["## En Çok Harcama Yapılan İşyerleri", "",
                _table(["İşyeri", "Kategori", "Tutar", "İşlem"],
                       [[m["merchant"], m["category"] or "-", fmt_tl(m["amount"]), str(m["count"])]
                        for m in data["top_merchants"]], ["l", "l", "r", "r"]), ""]

    # Abonelikler
    out += ["## Abonelikler", ""]
    if data["subscriptions"]:
        out += [_table(["İşyeri", "Kart", "Kategori", "Aylık", "Görülen aylar"],
                       [[x["merchant"], f"*{x['card']}", x["category"] or "-", fmt_tl(x["monthly_amount"]),
                         ", ".join(x["months"])] for x in data["subscriptions"]], ["l", "l", "l", "r", "l"])]
        for d in data["duplicate_subscriptions"]:
            out.append(f"\n⚠️ **Mükerrer abonelik:** {d['merchant']} birden fazla karttan çekiliyor "
                       f"({', '.join('*' + c for c in d['cards'])}); aylık fazladan {fmt_tl(d['extra_monthly_cost'])}.")
    else:
        out.append("Tespit edilen abonelik yok.")
    out.append("")

    # Anomaliler
    out += ["## Dikkat Çeken İşlemler", ""]
    if data["anomalies"]:
        out.append(_table(["Tarih", "İşyeri", "Kart", "Tutar", "Neden"],
                          [[a["date"], a["merchant"], f"*{a['card']}", fmt_tl(a["amount"]),
                            "; ".join(TYPE_LABELS.get(t, t) for t in a["types"])] for a in data["anomalies"]],
                          ["l", "l", "l", "r", "l"]))
    else:
        out.append("Bu ay anormal işlem tespit edilmedi.")
    out.append("")

    # Taksitler
    out += ["## Taksit Yükü", ""]
    inst = data["installments"]
    if inst["months"]:
        out.append(_table(["Ay", "Ödenecek taksit"], [[m["month"], fmt_tl(m["amount"])] for m in inst["months"]], ["l", "r"]))
        out += ["", _table(["İşyeri", "Kart", "Aylık", "Ödenen", "Kalan"],
                           [[p["merchant"], f"*{p['card']}", fmt_tl(p["monthly_amount"]), p["paid"],
                             fmt_tl(p["remaining_amount"])] for p in inst["plans"]], ["l", "l", "r", "l", "r"])]
    else:
        out.append("Kalan taksit yok.")
    out.append("")

    # Kart maliyetleri
    out += ["## Kart Maliyetleri", ""]
    if data["card_fees"]:
        out.append(_table(["Banka", "Kart", "Aidat", "Faiz", "Nakit avans ücreti", "Vergi", "Toplam"],
                          [[f["bank"], f"*{f['card']}", fmt_tl(f["annual_fee"]), fmt_tl(f["interest"]),
                            fmt_tl(f["cash_advance_fee"]), fmt_tl(f["tax"]), fmt_tl(f["total"])] for f in data["card_fees"]],
                          ["l", "l", "r", "r", "r", "r", "r"]))
    else:
        out.append("Bu ay kart maliyeti yok.")
    out.append("")

    # Borç yapılandırma (harcama/maliyet değil; bilgi amaçlı)
    if data.get("debt_restructuring"):
        out += ["## Borç Yapılandırma (Ekstre Erteleme / Bölme)", "",
                "_Harcama ve kart maliyetine dahil edilmez; faiz ve vergi kısımları Kart Maliyetleri'nde._", "",
                _table(["Tarih", "Açıklama", "Kart", "Taksit", "Anapara"],
                       [[t["date"], t["description"], f"*{t['card']}", t["installment"] or "-", fmt_tl(t["amount"])]
                        for t in data["debt_restructuring"]], ["l", "l", "l", "l", "r"]),
                "", f"**Toplam:** {fmt_tl(data['debt_restructuring_total'])}", ""]

    # Öneriler
    out += ["## Tasarruf Önerileri", ""]
    if advice and advice.suggestions:
        ops = {o["id"]: o for o in data["savings_opportunities"]}
        for i, sug in enumerate(advice.suggestions, 1):
            basis = ops[sug.opportunity_id]["basis"]
            out.append(f"{i}. **{sug.title}** — {sug.text}  \n   _Dayanak: {basis}_")
        if advice.dropped:
            out.append(f"\n_Not: rakamları doğrulanamayan {len(advice.dropped)} öneri rapordan çıkarıldı._")
    elif advice_error:
        out.append(f"_Öneriler üretilemedi: {advice_error}_")
    else:
        out.append("_Bu ay için öneri yok._")
    out += ["", "---", "_Rakamlar ekstre verisinden kodla hesaplanmıştır; yorumlar yerel LLM tarafından yazılmıştır._", ""]
    return "\n".join(out)
