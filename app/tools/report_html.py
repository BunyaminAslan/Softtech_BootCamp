"""Aylık raporu tek dosyalık, okunabilir bir HTML sayfasına çevirir (FR-22, FR-24).

Markdown raporuyla aynı veriyi (build_report_data) ve aynı doğrulanmış LLM metnini kullanır.
Sayfa kendi içinde tamamdır: harici CSS/JS/font/CDN yok (NFR-01 — rapor açılırken ağ isteği
yapılmaz). Ekstreden gelen tüm metinler (işyeri adı, açıklama) HTML-escape edilir.
"""

from __future__ import annotations

from html import escape

from app.agents.advisor import AdvisorResult
from app.tools.numbers import fmt_pct, fmt_tl
from app.tools.report_render import TYPE_LABELS

TR_MONTHS = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos",
             "Eylül", "Ekim", "Kasım", "Aralık"]

CSS = """
:root {
  color-scheme: light;
  --bg: #f6f7f9; --surface: #ffffff; --border: #e3e6ea; --track: #eef0f3;
  --text: #191919; --text-2: #5f6368; --accent: #257de0; --accent-soft: #e8f1fc;
  --s1: #257de0; --s2: #f47230; --s3: #00b894; --s4: #f2a600; --s5: #ee7fac; --s6: #008a17;
  --up: #b3261e; --down: #146c2e; --warn-bg: #fff6e0; --warn-border: #f2a600;
  --crit-bg: #fdecec; --crit-border: #dc3c3d;
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --bg: #111214; --surface: #1b1c1f; --border: #2e3035; --track: #2a2c31;
    --text: #efefef; --text-2: #a0a4aa; --accent: #338ced; --accent-soft: #1c2b3f;
    --s1: #338ced; --s2: #e76624; --s3: #00a888; --s4: #d28e05; --s5: #e24d8b; --s6: #0aac23;
    --up: #f28b82; --down: #81c995; --warn-bg: #3a2f12; --warn-border: #d28e05;
    --crit-bg: #3b1d1d; --crit-border: #eb6263;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.55 "Segoe UI", system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif; }
.page { max-width: 1040px; margin: 0 auto; padding: 32px 20px 48px; }
header.top { display: flex; justify-content: space-between; align-items: flex-end; gap: 16px;
  flex-wrap: wrap; margin-bottom: 20px; }
header.top h1 { margin: 0; font-size: 28px; letter-spacing: -0.01em; }
header.top .sub { color: var(--text-2); margin-top: 2px; }
.badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px;
  background: var(--accent-soft); color: var(--text); border: 1px solid var(--border); }
nav.toc { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 20px; }
nav.toc a { font-size: 13px; color: var(--text-2); text-decoration: none; padding: 4px 10px;
  border: 1px solid var(--border); border-radius: 999px; background: var(--surface); }
nav.toc a:hover { color: var(--text); border-color: var(--accent); }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 16px; }
.kpi { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
.kpi .label { font-size: 12px; color: var(--text-2); text-transform: uppercase; letter-spacing: .04em; }
.kpi .value { font-size: 24px; font-weight: 650; margin-top: 4px; font-variant-numeric: tabular-nums; }
.kpi .note { font-size: 13px; color: var(--text-2); margin-top: 2px; }
.kpi.hero { border-color: var(--accent); }
section.card { background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
  padding: 20px 22px; margin-bottom: 16px; }
section.card h2 { margin: 0 0 14px; font-size: 18px; }
section.card h3 { margin: 18px 0 10px; font-size: 15px; color: var(--text-2); font-weight: 600; }
.lead { margin: 12px 0 0; padding: 12px 14px; border-left: 3px solid var(--accent);
  background: var(--accent-soft); border-radius: 0 8px 8px 0; }
.muted { color: var(--text-2); }
.empty { color: var(--text-2); font-style: italic; margin: 0; }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
th { font-size: 12px; color: var(--text-2); font-weight: 600; text-transform: uppercase; letter-spacing: .03em; }
td.r, th.r { text-align: right; white-space: nowrap; }
tbody tr:hover { background: var(--accent-soft); }
.table-wrap { overflow-x: auto; }
/* Yatay çubuklar: tek seri → tek renk, değer etiketi metin renginde */
.bars { display: grid; grid-template-columns: minmax(120px, 190px) 1fr auto; gap: 8px 12px; align-items: center; }
.bars .name { font-size: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bars .track { height: 14px; background: var(--track); border-radius: 4px; position: relative; }
.bars .fill { height: 100%; background: var(--s1); border-radius: 0 4px 4px 0; min-width: 2px; }
.bars .val { font-size: 13px; white-space: nowrap; font-variant-numeric: tabular-nums; text-align: right; }
.bars .val small { color: var(--text-2); margin-left: 6px; }
/* Kart dağılımı: segmentli tek çubuk + lejant */
.stack { display: flex; height: 22px; border-radius: 4px; overflow: hidden; gap: 2px; margin: 4px 0 12px; }
.stack span { display: block; height: 100%; }
.legend { display: flex; flex-wrap: wrap; gap: 6px 18px; font-size: 13px; margin-bottom: 6px; }
.legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 6px; vertical-align: 0; }
.chg { white-space: nowrap; font-weight: 600; }
.chg.up { color: var(--up); } .chg.down { color: var(--down); } .chg.flat { color: var(--text-2); font-weight: 400; }
.alert { border-radius: 10px; padding: 10px 14px; margin-top: 12px; border: 1px solid; }
.alert.warn { background: var(--warn-bg); border-color: var(--warn-border); }
.alert.crit { background: var(--crit-bg); border-color: var(--crit-border); }
.tag { display: inline-block; font-size: 12px; padding: 1px 8px; border-radius: 999px;
  border: 1px solid var(--border); margin: 1px 4px 1px 0; white-space: nowrap; }
.months { display: flex; gap: 3px; }
.months span { font-size: 11px; padding: 1px 5px; border-radius: 4px; background: var(--track); color: var(--text-2); }
.sugs { list-style: none; padding: 0; margin: 0; display: grid; gap: 12px; counter-reset: s; }
.sugs li { border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px 12px 56px; position: relative; }
.sugs li::before { counter-increment: s; content: counter(s); position: absolute; left: 16px; top: 14px;
  width: 26px; height: 26px; border-radius: 50%; background: var(--accent); color: #fff;
  font-weight: 700; font-size: 13px; display: grid; place-items: center; }
.sugs .t { font-weight: 650; margin-bottom: 4px; }
.sugs .basis { font-size: 13px; color: var(--text-2); margin-top: 6px; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
@media (max-width: 760px) { .grid2 { grid-template-columns: 1fr; } .bars { grid-template-columns: 110px 1fr auto; } }
footer { color: var(--text-2); font-size: 13px; text-align: center; margin-top: 24px; }
@media print {
  body { background: #fff; } .page { padding: 0; max-width: none; } nav.toc { display: none; }
  section.card, .kpi { break-inside: avoid; border-color: #ccc; }
  * { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
}
"""

CARD_COLORS = ["var(--s1)", "var(--s2)", "var(--s3)", "var(--s4)", "var(--s5)", "var(--s6)"]


def _e(value: object) -> str:
    return escape(str(value), quote=True)


def month_label(month: str) -> str:
    """'2026-11' → 'Kasım 2026'."""
    year, m = month.split("-")
    return f"{TR_MONTHS[int(m) - 1]} {year}"


def _change(pct: float | None, *, higher_is_worse: bool = True) -> str:
    """Değişim yüzdesi: ok + işaretli metin (renk tek başına anlam taşımaz)."""
    if pct is None:
        return '<span class="chg flat">–</span>'
    if abs(pct) < 0.05:
        return f'<span class="chg flat">{_e(fmt_pct(pct))}</span>'
    up = pct > 0
    cls = ("up" if up else "down") if higher_is_worse else ("down" if up else "up")
    arrow, word = ("▲", "artış") if up else ("▼", "azalış")
    return f'<span class="chg {cls}" title="{word}">{arrow} {_e(fmt_pct(abs(pct)))}</span>'


def _table(headers: list[str], rows: list[list[str]], align: str) -> str:
    """align: her sütun için 'l' veya 'r'. Hücreler çağıran tarafından escape edilmiş HTML'dir."""
    th = "".join(f'<th class="{"r" if a == "r" else ""}">{_e(h)}</th>' for h, a in zip(headers, align))
    body = "".join(
        "<tr>" + "".join(f'<td class="{"r" if a == "r" else ""}">{c}</td>' for c, a in zip(r, align)) + "</tr>"
        for r in rows)
    return f'<div class="table-wrap"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def _bars(items: list[tuple[str, float, str]]) -> str:
    """Yatay çubuk grafik. items: (ad, değer, sağdaki ek bilgi). Ölçek en büyük değere göre."""
    peak = max((v for _, v, _ in items), default=0) or 1
    rows = []
    for name, value, extra in items:
        width = max(0.0, value / peak * 100)
        tip = f"{name}: {fmt_tl(value)}" + (f" ({extra})" if extra else "")
        rows.append(
            f'<div class="name" title="{_e(name)}">{_e(name)}</div>'
            f'<div class="track" title="{_e(tip)}"><div class="fill" style="width:{width:.1f}%"></div></div>'
            f'<div class="val">{_e(fmt_tl(value))}' + (f"<small>{_e(extra)}</small>" if extra else "") + "</div>")
    return f'<div class="bars" role="img" aria-label="Çubuk grafik">{"".join(rows)}</div>'


def _kpi(label: str, value: str, note: str = "", hero: bool = False) -> str:
    return (f'<div class="kpi{" hero" if hero else ""}"><div class="label">{_e(label)}</div>'
            f'<div class="value">{_e(value)}</div>' + (f'<div class="note">{note}</div>' if note else "") + "</div>")


def _section(sid: str, title: str, body: str) -> str:
    return f'<section class="card" id="{sid}"><h2>{_e(title)}</h2>{body}</section>'


def render_html(data: dict, advice: AdvisorResult | None, advice_error: str | None = None) -> str:
    s = data["summary"]
    month = data["month"]
    parts: list[str] = []
    toc: list[tuple[str, str]] = []

    def add(sid: str, title: str, body: str) -> None:
        toc.append((sid, title))
        parts.append(_section(sid, title, body))

    # --- Özet kartları
    prev_note = ""
    if s["previous_total"] is not None:
        prev_note = (f"{_e(month_label(s['previous_month']))}: {_e(fmt_tl(s['previous_total']))} · "
                     f"{_change(s['change_pct'])}")
    inst = data["installments"]
    next_inst = inst["months"][0] if inst["months"] else None
    kpis = [
        _kpi("Toplam harcama", fmt_tl(s["total_spend"]),
             f"{s['transaction_count']} işlem" + (f" · {prev_note}" if prev_note else ""), hero=True),
        _kpi("Aktif abonelikler", fmt_tl(data["subscription_monthly_total"]),
             f"aylık · {len(data['subscriptions'])} abonelik"),
        _kpi("Kalan taksit yükü", fmt_tl(inst["total"]),
             f"{_e(month_label(next_inst['month']))}: {_e(fmt_tl(next_inst['amount']))}" if next_inst else "kalan taksit yok"),
        _kpi("Kart maliyetleri", fmt_tl(data["card_fees_total"]), "aidat, faiz, ücret, vergi"),
    ]
    if data.get("debt_restructuring_total"):
        kpis.append(_kpi("Borç yapılandırma", fmt_tl(data["debt_restructuring_total"]), "anapara · harcama değil"))
    summary = f'<div class="kpis">{"".join(kpis)}</div>'
    for note in data["coverage_notes"]:
        summary += f'<div class="alert warn">⚠️ {_e(note)}</div>'
    if advice:
        summary += f'<p class="lead">{_e(advice.summary)}</p>'
    add("ozet", "Özet", summary)

    # --- Kategori dağılımı
    cats = data["categories"]
    body = _bars([(c["category"] or "Kategorisiz", c["amount"], f"{fmt_pct(c['pct'])} · {c['count']} işlem")
                  for c in cats]) if cats else '<p class="empty">Bu ay harcama yok.</p>'
    add("kategoriler", "Kategori Dağılımı", body)

    # --- Değişim
    if data["compared_months"]:
        n = len(data["compared_months"])
        rows = [[_e(c["category"] or "Kategorisiz"), _e(fmt_tl(c["current"])), _e(fmt_tl(c["previous"])),
                 _change(c["change_pct"]), _e(fmt_tl(c["avg_prev_3m"])), _change(c["change_vs_avg_pct"])]
                for c in data["category_changes"]]
        body = (f'<p class="muted" style="margin-top:-6px">Karşılaştırılan aylar: '
                f'{_e(", ".join(month_label(m) for m in data["compared_months"]))}. '
                f'▲ artış, ▼ azalış.</p>'
                + _table(["Kategori", "Bu ay", "Önceki ay", "Değişim", f"Ort. ({n} ay)", "Ort.'ya göre"],
                         rows, "lrrrrr"))
        add("degisim", "Önceki Aylara Göre Değişim", body)

    # --- Kartlar + en çok harcanan işyerleri (yan yana)
    cards = data["cards"]
    if cards:
        segs = "".join(
            f'<span style="width:{max(c["pct"], 0.5):.2f}%;background:{CARD_COLORS[i % len(CARD_COLORS)]}" '
            f'title="{_e(c["bank"])} *{_e(c["card"])}: {_e(fmt_tl(c["amount"]))} ({_e(fmt_pct(c["pct"]))})"></span>'
            for i, c in enumerate(cards))
        legend = "".join(
            f'<span><i style="background:{CARD_COLORS[i % len(CARD_COLORS)]}"></i>{_e(c["bank"])} *{_e(c["card"])}</span>'
            for i, c in enumerate(cards))
        rows = [[_e(c["bank"]), f"*{_e(c['card'])}", _e(fmt_tl(c["amount"])), _e(fmt_pct(c["pct"])), str(c["count"])]
                for c in cards]
        card_body = (f'<div class="stack" role="img" aria-label="Kart payları">{segs}</div>'
                     f'<div class="legend">{legend}</div>'
                     + _table(["Banka", "Kart", "Tutar", "Pay", "İşlem"], rows, "llrrr"))
    else:
        card_body = '<p class="empty">Kart verisi yok.</p>'
    top = data["top_merchants"]
    top_body = _table(["İşyeri", "Kategori", "Tutar", "İşlem"],
                      [[_e(m["merchant"]), _e(m["category"] or "-"), _e(fmt_tl(m["amount"])), str(m["count"])]
                       for m in top], "llrr") if top else '<p class="empty">İşyeri verisi yok.</p>'
    toc.append(("kartlar", "Kartlar ve İşyerleri"))
    parts.append(f'<div class="grid2" id="kartlar">{_section("kart-dagilimi", "Kart Dağılımı", card_body)}'
                 f'{_section("isyerleri", "En Çok Harcama Yapılan İşyerleri", top_body)}</div>')

    # --- Abonelikler
    subs = data["subscriptions"]
    if subs:
        rows = [[_e(x["merchant"]), f"*{_e(x['card'])}", _e(x["category"] or "-"), _e(fmt_tl(x["monthly_amount"])),
                 '<div class="months">' + "".join(f"<span>{_e(m)}</span>" for m in x["months"]) + "</div>"]
                for x in subs]
        body = _table(["İşyeri", "Kart", "Kategori", "Aylık", "Görülen aylar"], rows, "lllrl")
        for d in data["duplicate_subscriptions"]:
            body += (f'<div class="alert warn">⚠️ <strong>Mükerrer abonelik:</strong> {_e(d["merchant"])} birden '
                     f'fazla karttan çekiliyor ({_e(", ".join("*" + c for c in d["cards"]))}); aylık fazladan '
                     f'<strong>{_e(fmt_tl(d["extra_monthly_cost"]))}</strong>.</div>')
    else:
        body = '<p class="empty">Tespit edilen abonelik yok.</p>'
    add("abonelikler", "Abonelikler", body)

    # --- Anomaliler
    an = data["anomalies"]
    if an:
        rows = [[_e(a["date"]), _e(a["merchant"]), f"*{_e(a['card'])}", f"<strong>{_e(fmt_tl(a['amount']))}</strong>",
                 "".join(f'<span class="tag">{_e(TYPE_LABELS.get(t, t))}</span>' for t in a["types"])] for a in an]
        body = _table(["Tarih", "İşyeri", "Kart", "Tutar", "Neden"], rows, "lllrl")
    else:
        body = '<p class="empty">Bu ay anormal işlem tespit edilmedi.</p>'
    add("dikkat", "Dikkat Çeken İşlemler", body)

    # --- Taksitler
    if inst["months"]:
        body = "<h3>Önümüzdeki aylarda ödenecek</h3>" + _bars(
            [(month_label(m["month"]), m["amount"], "") for m in inst["months"]])
        body += "<h3>Taksit planları</h3>" + _table(
            ["İşyeri", "Kart", "Aylık", "Ödenen", "Kalan"],
            [[_e(p["merchant"]), f"*{_e(p['card'])}", _e(fmt_tl(p["monthly_amount"])), _e(p["paid"]),
              _e(fmt_tl(p["remaining_amount"]))] for p in inst["plans"]], "llrlr")
    else:
        body = '<p class="empty">Kalan taksit yok.</p>'
    add("taksit", "Taksit Yükü", body)

    # --- Kart maliyetleri
    if data["card_fees"]:
        body = _table(["Banka", "Kart", "Aidat", "Faiz", "Nakit avans ücreti", "Vergi", "Toplam"],
                      [[_e(f["bank"]), f"*{_e(f['card'])}", _e(fmt_tl(f["annual_fee"])), _e(fmt_tl(f["interest"])),
                        _e(fmt_tl(f["cash_advance_fee"])), _e(fmt_tl(f["tax"])), f"<strong>{_e(fmt_tl(f['total']))}</strong>"]
                       for f in data["card_fees"]], "llrrrrr")
    else:
        body = '<p class="empty">Bu ay kart maliyeti yok.</p>'
    add("maliyet", "Kart Maliyetleri", body)

    # --- Borç yapılandırma
    if data.get("debt_restructuring"):
        body = ('<p class="muted" style="margin-top:-6px">Harcama ve kart maliyetine dahil edilmez; faiz ve vergi '
                'kısımları Kart Maliyetleri\'nde.</p>'
                + _table(["Tarih", "Açıklama", "Kart", "Taksit", "Anapara"],
                         [[_e(t["date"]), _e(t["description"]), f"*{_e(t['card'])}", _e(t["installment"] or "-"),
                           _e(fmt_tl(t["amount"]))] for t in data["debt_restructuring"]], "llllr")
                + f'<p style="text-align:right;margin:10px 0 0"><strong>Toplam: '
                  f'{_e(fmt_tl(data["debt_restructuring_total"]))}</strong></p>')
        add("yapilandirma", "Borç Yapılandırma (Ekstre Erteleme / Bölme)", body)

    # --- Öneriler
    if advice and advice.suggestions:
        ops = {o["id"]: o for o in data["savings_opportunities"]}
        items = "".join(
            f'<li><div class="t">{_e(sug.title)}</div><div>{_e(sug.text)}</div>'
            f'<div class="basis">Dayanak: {_e(ops[sug.opportunity_id]["basis"])}</div></li>'
            for sug in advice.suggestions)
        body = f'<ol class="sugs">{items}</ol>'
        if advice.dropped:
            body += (f'<p class="muted">Not: rakamları doğrulanamayan {len(advice.dropped)} öneri '
                     f'rapordan çıkarıldı.</p>')
    elif advice_error:
        body = f'<div class="alert crit">Öneriler üretilemedi: {_e(advice_error)}</div>'
    else:
        body = '<p class="empty">Bu ay için öneri yok.</p>'
    add("oneriler", "Tasarruf Önerileri", body)

    nav = "".join(f'<a href="#{sid}">{_e(t)}</a>' for sid, t in toc)
    title = f"Aylık Harcama Raporu — {month_label(month)}"
    return f"""<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)}</title>
<style>{CSS}</style>
</head>
<body>
<div class="page">
<header class="top">
  <div><h1>Aylık Harcama Raporu</h1><div class="sub">{_e(month_label(month))} · {_e(month)}</div></div>
  <span class="badge">🔒 Yerel analiz — veri bilgisayardan çıkmadı</span>
</header>
<nav class="toc">{nav}</nav>
{"".join(parts)}
<footer>Rakamlar ekstre verisinden kodla hesaplanmıştır; yorumlar yerel LLM tarafından yazılmıştır.</footer>
</div>
</body>
</html>
"""
