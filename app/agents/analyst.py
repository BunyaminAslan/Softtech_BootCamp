"""Analist agent'ı (doc.md §9.3).

Sayısal soruları yalnızca parametreli analiz araçlarıyla (app/tools/sql_queries.py) cevaplar.
Serbest SQL yoktur; LLM rakam hesaplamaz, araç çıktısındaki rakamları kullanır.
Eğitimdeki Hafta 5 desenini izler: `create_agent` + araçlar + `recursion_limit`.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from langchain.agents import create_agent
from langchain_core.tools import tool

from app import trace
from app.tools.numbers import find_unverified_numbers
from app.tools.sql_queries import Analytics

log = logging.getLogger(__name__)

RECURSION_LIMIT = 12
MAX_REGENERATIONS = 1  # doğrulanamayan rakam varsa geri bildirimle yeniden üretim sayısı


def build_analyst_tools(analytics: Analytics) -> list:
    def dump(result: dict) -> str:
        return json.dumps(result, ensure_ascii=False)

    @tool
    def data_coverage() -> str:
        """Yüklü ekstrelerin kapsadığı ayları ve kartları döner. Hangi dönem için veri olduğunu öğrenmek için kullan."""
        return dump(analytics.data_coverage())

    @tool
    def spend_by_category(start: str, end: str, card: str | None = None) -> str:
        """Ay aralığında kategori bazında harcama toplamı, yüzdesi ve işlem adedi.
        start/end: 'YYYY-MM' (tek ay için ikisi aynı). card: kartın son 4 hanesi (opsiyonel)."""
        return dump(analytics.spend_by_category(start, end, card))

    @tool
    def category_changes(month: str) -> str:
        """Bir ayın kategori harcamalarını önceki ay ve önceki 3 ay ortalamasıyla karşılaştırır (değişim yüzdeleri dahil).
        month: 'YYYY-MM'. 'Arttı mı / azaldı mı' soruları için kullan."""
        return dump(analytics.category_changes(month))

    @tool
    def monthly_trend(category: str | None = None, months: int = 3, end: str | None = None) -> str:
        """Son `months` ayın aylık harcama serisi. category verilmezse toplam harcama. end: 'YYYY-MM' (opsiyonel)."""
        return dump(analytics.monthly_trend(category, months, end))

    @tool
    def spend_by_card(start: str, end: str) -> str:
        """Ay aralığında kart bazında harcama dağılımı. start/end: 'YYYY-MM'."""
        return dump(analytics.spend_by_card(start, end))

    @tool
    def top_merchants(start: str, end: str, n: int = 5) -> str:
        """Ay aralığında en çok harcama yapılan n işyeri. start/end: 'YYYY-MM'."""
        return dump(analytics.top_merchants(start, end, n))

    @tool
    def find_transactions(merchant: str | None = None, category: str | None = None, start: str | None = None,
                          end: str | None = None, min_amount: float | None = None, max_amount: float | None = None,
                          card: str | None = None, txn_type: str | None = None, limit: int = 50) -> str:
        """Filtrelere uyan işlemleri listeler (tarih, işyeri, tutar, kart). Dayanak işlem göstermek için kullan.
        merchant: işyeri adının bir kısmı. start/end: 'YYYY-MM'. txn_type: harcama|odeme|iade|ucret|faiz|nakit_avans|borc_yapilandirma."""
        return dump(analytics.find_transactions(merchant, category, start, end, min_amount, max_amount,
                                                card, txn_type, limit))

    @tool
    def find_subscriptions(month: str | None = None) -> str:
        """Düzenli tekrar eden abonelikleri ve farklı kartlardan çekilen mükerrer abonelikleri bulur; her
        aboneliğin ay ay tahsilatlarını içerir. month ('YYYY-MM') verilirse o ay tahsilatı olan abonelikleri, o
        aydaki tutarlarını ve o ayın abonelik toplamını (month_total) döndürür. 'Ağustos'ta hangi aboneliklere ne
        kadar ödedim?' gibi sorular için month ver."""
        return dump(analytics.find_subscriptions(month))

    @tool
    def find_anomalies(start: str, end: str) -> str:
        """Ay aralığındaki anormal işlemleri bulur (yüksek tutar, yeni işyeri, aynı gün mükerrer). start/end: 'YYYY-MM'."""
        return dump(analytics.find_anomalies(start, end))

    @tool
    def installment_load(months_ahead: int = 6) -> str:
        """Kalan taksitlerin aylara göre dağılımı (son veri ayından sonraki gelecek aylar dahil) ve aktif taksit
        planları. 'Aralık'ta / gelecek ay ne kadar taksit ödeyeceğim?' soruları için kullan."""
        return dump(analytics.installment_load(months_ahead))

    @tool
    def card_fees(start: str, end: str) -> str:
        """Kart bazında maliyetler: yıllık aidat, faiz, nakit avans ücreti, vergi. start/end: 'YYYY-MM'."""
        return dump(analytics.card_fees(start, end))

    return [data_coverage, spend_by_category, category_changes, monthly_trend, spend_by_card, top_merchants,
            find_transactions, find_subscriptions, find_anomalies, installment_load, card_fees]


def system_prompt(today: date, months: list[str]) -> str:
    coverage = ", ".join(months) if months else "veri yok"
    return (
        "Sen kredi kartı harcamalarını analiz eden bir finans analistisin. Türkçe cevap ver.\n"
        f"Bugünün tarihi: {today:%Y-%m-%d}. Yüklü veri bu ayları kapsıyor: {coverage}.\n"
        "ARAÇ SEÇİMİ:\n"
        "- abonelik / düzenli ödeme / mükerrer abonelik → find_subscriptions (kategoriye bakma; faturalar ve spor "
        "salonu da abonelik olabilir)\n"
        "- anormal / şüpheli / mükerrer işlem → find_anomalies; taksit / gelecek ay ödemeleri → installment_load\n"
        "- faiz / aidat / kart ücreti → card_fees; kategori dağılımı → spend_by_category; "
        "artış/azalış → category_changes; belirli işyeri/işlem → find_transactions\n"
        "KURALLAR:\n"
        "- Her sayısal soru için araçları kullan. Rakamları YALNIZCA araç çıktılarından al; kendin toplama, "
        "çıkarma, yüzde veya ortalama hesaplama. Gerekli rakam araçta yoksa bunu söyle.\n"
        "- Ay parametreleri 'YYYY-MM' biçimindedir. 'Bu ay', 'geçen ay' gibi ifadeleri bugünün tarihine ve "
        "yüklü veri aylarına göre çöz; soruda dönem hiç belirtilmemişse ve tahmin edilemiyorsa hangi dönem "
        "olduğunu sor.\n"
        "- Veri yoksa 'Bu bilgi yüklenen ekstrelerde yok' de; tahmin yapma. AMA önce ilgili aracı çağır: veri "
        "aylarından sonraki aylar için kalan taksit ödemeleri installment_load çıktısında VARDIR (gelecek ay "
        "taksit sorusu 'veri yok' değildir).\n"
        "- Oran, kat, pay yüzdesi, yıllık tutar gibi türetilmiş rakamlar YAZMA (araç vermediyse). Araç çıktısında "
        "olmayan tarih, tutar veya alan uydurma.\n"
        "- Cevabın sonunda dayanak işlemleri veya kullandığın analizi kısaca belirt (tarih, işyeri, tutar).\n"
        "- Tutarları '1.234,56 TL', tarihleri araç çıktısındaki gibi 'YYYY-AA-GG' biçiminde yaz. Düşünme sürecini yazma."
    )


@dataclass
class AnalystAnswer:
    answer: str
    tools_used: list[str] = field(default_factory=list)
    tool_outputs: list[dict] = field(default_factory=list)
    evidence_ids: list[int] = field(default_factory=list)
    unverified_numbers: list[str] = field(default_factory=list)  # son cevapta kalan doğrulanamayanlar
    attempts: int = 1

    @property
    def verified(self) -> bool:
        return not self.unverified_numbers


def _collect_ids(data: Any, out: set[int]) -> None:
    if isinstance(data, dict):
        if "transactions" in data or "anomalies" in data:
            for t in data.get("transactions", []) + data.get("anomalies", []):
                if isinstance(t, dict) and isinstance(t.get("id"), int):
                    out.add(t["id"])
        out.update(i for i in data.get("txn_ids", []) if isinstance(i, int))
        for v in data.values():
            _collect_ids(v, out)
    elif isinstance(data, list):
        for v in data:
            _collect_ids(v, out)


class AnalystAgent:
    def __init__(self, analytics: Analytics, model=None, today: date | None = None) -> None:
        from app.llm import get_chat_model

        self.analytics = analytics
        months = analytics.data_coverage()["data"]["months"]
        self.agent = create_agent(
            model=model or get_chat_model(max_tokens=3000),
            tools=build_analyst_tools(analytics),
            system_prompt=system_prompt(today or date.today(), months),
        )

    def ask(self, question: str) -> AnalystAnswer:
        """Soruyu cevaplar; cevaptaki rakamlar araç çıktılarında yoksa bir kez yeniden ürettirir (BR-07)."""
        messages: list = [("user", question)]
        tools_used: list[str] = []
        outputs: list[dict] = []
        answer = AnalystAnswer("")
        for attempt in range(1, MAX_REGENERATIONS + 2):
            result = self.agent.invoke({"messages": messages}, config={"recursion_limit": RECURSION_LIMIT})
            all_messages = result["messages"]
            for m in all_messages[len(messages):]:  # yalnızca bu turda eklenen mesajlar
                tools_used += [call["name"] for call in getattr(m, "tool_calls", None) or []]
                if getattr(m, "type", None) == "tool":
                    try:
                        outputs.append(json.loads(m.content))
                    except (TypeError, json.JSONDecodeError):
                        outputs.append({"raw": m.content})
            text = str(all_messages[-1].content).strip()
            ids: set[int] = set()
            _collect_ids(outputs, ids)
            answer = AnalystAnswer(text, list(tools_used), list(outputs), sorted(ids),
                                   find_unverified_numbers(text, outputs + [question]), attempt)
            log.info("analist deneme %d: araçlar=%s doğrulanamayan=%s", attempt, tools_used, answer.unverified_numbers)
            if answer.verified:
                trace.emit(trace.ANALYST, "Cevabımdaki rakamlar araç çıktılarıyla doğrulandı; Supervisor'a iletiyorum.")
                break
            trace.emit(trace.ANALYST, "Cevabımda araç çıktısında olmayan rakam var (" + ", ".join(answer.unverified_numbers)
                       + ") → yalnızca araç rakamlarıyla yeniden yazıyorum.")
            messages = list(all_messages) + [(
                "user",
                "Cevabındaki şu rakam/tarihler araç çıktılarında yok: " + ", ".join(answer.unverified_numbers)
                + ". Hesaplama yapmadan, yalnızca araç çıktılarındaki rakam ve tarihleri kullanarak cevabı yeniden yaz.",
            )]
        return answer
