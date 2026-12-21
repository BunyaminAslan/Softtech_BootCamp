"""Danışman agent'ı (doc.md §9.4).

Girdi: kodla hesaplanmış rapor verisi ve tasarruf fırsatları. Çıktı: kısa yorum + tasarruf önerileri.
- Araç kullanmaz, rakam hesaplamaz; yalnızca verilen rakamları kullanır.
- Post-check: metindeki her rakam girdide bulunmalı. Bulunmayan rakam varsa geri bildirimle yeniden
  üretilir (en fazla MAX_REGENERATIONS). Yine geçemeyen öneri rapordan çıkarılır, özet yerine
  deterministik özet kullanılır. Böylece raporda girdide olmayan rakam bulunmaz (§12.2).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from app import trace
from app.tools.numbers import find_unverified_numbers, fmt_pct, fmt_tl

log = logging.getLogger(__name__)

MAX_REGENERATIONS = 2


class Suggestion(BaseModel):
    opportunity_id: str = Field(description="Dayandığı tasarruf fırsatının id'si (girdideki savings_opportunities)")
    title: str = Field(description="Kısa başlık")
    text: str = Field(description="1-3 cümlelik somut öneri; rakamları girdideki biçimiyle aynen kullan")


class AdvisorOutput(BaseModel):
    summary: str = Field(description="Ayın 2-4 cümlelik değerlendirmesi")
    suggestions: list[Suggestion]


@dataclass
class AdvisorResult:
    summary: str
    suggestions: list[Suggestion]
    attempts: int
    unverified: list[str] = field(default_factory=list)  # son denemede kalan doğrulanamayan rakamlar
    dropped: list[str] = field(default_factory=list)  # çıkarılan öneri başlıkları
    used_fallback_summary: bool = False


# (prompt mesajları) → AdvisorOutput. Testlerde sahte fonksiyon verilir.
AdvisorLLM = Callable[[list[tuple[str, str]]], AdvisorOutput]

SYSTEM_PROMPT = (
    "Sen kişisel finans danışmanısın. Kullanıcının kredi kartı harcamalarının aylık analizini "
    "yorumlayıp tasarruf önerileri yazarsın. Türkçe yaz.\n"
    "KESİN KURALLAR:\n"
    "- Yalnızca girdideki rakamları kullan. Hiçbir hesaplama yapma (toplama, çarpma, yüzde, yıllığa çevirme yok). "
    "Rakamları girdideki yazımıyla aynen kopyala (örn. '2.759,88 TL', '%20,6').\n"
    "- Her öneri girdideki savings_opportunities listesinden birine dayanmalı; opportunity_id alanına onun id'sini yaz.\n"
    "- Önerilerin somut olsun: ne yapılmalı ve ne kadar tasarruf/maliyet söz konusu (facts alanındaki rakamlarla).\n"
    "- Yatırım tavsiyesi verme. Bilgi uydurma. Düşünme sürecini yazma.\n"
    "- summary: ayın toplam harcamasını, önceki aya göre değişimi ve öne çıkan 1-2 noktayı anlat."
)


def advisor_input(data: dict) -> dict:
    """LLM'e gidecek, biçimlendirilmiş (kopyalanabilir rakamlı) özet girdi."""
    s = data["summary"]
    return {
        "month": data["month"],
        "summary": {
            "total_spend": fmt_tl(s["total_spend"]),
            "previous_month": s["previous_month"],
            "previous_total": fmt_tl(s["previous_total"]) if s["previous_total"] is not None else None,
            "change_pct": fmt_pct(s["change_pct"]) if s["change_pct"] is not None else None,
            "transaction_count": s["transaction_count"],
        },
        "coverage_notes": data["coverage_notes"],
        "top_categories": [{"category": c["category"], "amount": fmt_tl(c["amount"]), "pct": fmt_pct(c["pct"])}
                           for c in data["categories"][:6]],
        "category_changes": [
            {"category": c["category"], "current": fmt_tl(c["current"]),
             "previous": fmt_tl(c["previous"]) if c["previous"] is not None else None,
             "change_pct": fmt_pct(c["change_pct"]) if c["change_pct"] is not None else None}
            for c in data["category_changes"][:6]
        ],
        "subscription_monthly_total": fmt_tl(data["subscription_monthly_total"]),
        "installments_remaining_total": fmt_tl(data["installments"]["total"]),
        "card_fees_total": fmt_tl(data["card_fees_total"]),
        "savings_opportunities": data["savings_opportunities"],
    }


def llm_advise(messages: list[tuple[str, str]]) -> AdvisorOutput:
    from app.llm import get_chat_model

    return get_chat_model(max_tokens=8000).with_structured_output(AdvisorOutput, method="json_schema").invoke(messages)


def fallback_summary(data: dict) -> str:
    s = data["summary"]
    text = f"{data['month']} döneminde toplam harcama {fmt_tl(s['total_spend'])}."
    if s["change_pct"] is not None:
        text += f" Önceki aya ({s['previous_month']}) göre değişim {fmt_pct(s['change_pct'])}."
    if data["categories"]:
        top = data["categories"][0]
        text += f" En yüksek kategori {top['category']} ({fmt_tl(top['amount'])}, {fmt_pct(top['pct'])})."
    return text


class AdvisorAgent:
    def __init__(self, llm: AdvisorLLM = llm_advise) -> None:
        self.llm = llm

    def advise(self, data: dict) -> AdvisorResult:
        source = advisor_input(data)
        valid_ids = {o["id"] for o in data["savings_opportunities"]}
        messages: list[tuple[str, str]] = [
            ("system", SYSTEM_PROMPT),
            ("user", "GİRDİ:\n" + json.dumps(source, ensure_ascii=False, indent=1)),
        ]
        log.info("danışman: %d tasarruf fırsatı (kodla hesaplandı) LLM'e gönderiliyor", len(valid_ids))
        trace.emit(trace.ADVISOR, f"Kodla hesaplanan {len(valid_ids)} tasarruf fırsatını yorumlatıyorum.")
        output: AdvisorOutput | None = None
        unverified: list[str] = []
        attempts = 0
        for attempts in range(1, MAX_REGENERATIONS + 2):
            output = self.llm(messages)
            output.suggestions = [s for s in output.suggestions if s.opportunity_id in valid_ids]
            text = output.summary + "\n" + "\n".join(f"{s.title} {s.text}" for s in output.suggestions)
            unverified = find_unverified_numbers(text, source)
            log.info("danışman deneme %d: doğrulanamayan rakamlar %s", attempts, unverified)
            trace.emit(trace.ADVISOR, "Önerilerdeki rakamlar girdiyle doğrulandı." if not unverified else
                       "Girdide olmayan rakamlar var (" + ", ".join(unverified) + ") → yeniden yazdırıyorum.")
            if not unverified:
                return AdvisorResult(output.summary, output.suggestions, attempts)
            messages = messages[:2] + [(
                "user",
                "Önceki cevabındaki şu rakamlar girdide yok: " + ", ".join(unverified)
                + ". Hesaplama yapma; yalnızca girdideki rakamları aynen kullanarak cevabı yeniden yaz.",
            )]

        # Son çare: doğrulanamayan rakam içeren kısımları at
        kept, dropped = [], []
        for s in output.suggestions:
            (dropped if find_unverified_numbers(f"{s.title} {s.text}", source) else kept).append(s)
        bad_summary = bool(find_unverified_numbers(output.summary, source))
        return AdvisorResult(
            summary=fallback_summary(data) if bad_summary else output.summary,
            suggestions=kept, attempts=attempts, unverified=unverified,
            dropped=[s.title for s in dropped], used_fallback_summary=bad_summary,
        )
