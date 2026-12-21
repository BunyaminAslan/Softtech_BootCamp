"""Arama agent'ı — agentic (corrective) RAG, LangGraph (doc.md §10, FR-27).

Saf vektör araması soruyu anlamaz ("Ağustos ayında" filtre olmaz), her zaman en yakın k sonucu döndürür
(eşleşme olmasa bile) ve sonuçları denetlemez. Bu agent:

    plan ──► retrieve ──► grade ──┬──► son
                ▲                 │ (ilgili sonuç yetersiz, deneme hakkı var)
                └──── retry ◄─────┘

- plan (LLM): soruyu anlar; arama ifadesini yeniden yazar, filtreleri (ekstre ayı, kategori, kart, ödemeler)
  ve adı geçen işyerlerini çıkarır.
- retrieve (kod): hibrit getirme — vektör araması + adı geçen işyerleri için metin eşleşmesi; adaylar birikir.
- grade (LLM): her adayı soruya göre değerlendirir (re-rank): yalnızca gerçekten ilgili olanların kimliklerini
  ilgi sırasıyla döndürür; yetersizse farklı ifade/filtreyle yeniden arama planı önerir.
- LLM rakam yazmaz: sonuç tablosu seçilen kimliklerin veritabanı kayıtlarıdır. Kısa açıklama notu rakam
  içermemeli; içerirse post-check (BR-07) ile atılır.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from datetime import date
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
import re

from pydantic import BaseModel, Field, create_model

from app import trace
from app.models import Category

# Aramada filtre olarak anlamlı kategoriler ('Diğer' bir filtre değildir)
SearchCategory = Enum("SearchCategory", {c.name: c.value for c in Category if c is not Category.OTHER}, type=str)
from app.tools.numbers import find_unverified_numbers
from app.tools.rag import TransactionIndex

log = logging.getLogger(__name__)

VECTOR_CANDIDATES = 20     # her turda vektör aramasından gelen aday sayısı
MAX_RETRIES = 1            # değerlendirme sonrası en fazla bir düzeltilmiş arama
MONTH_PATTERN = r"^\d{4}-\d{2}$"


class SearchPlan(BaseModel):
    analysis: str = Field(description="Önce kısaca yaz: soruda AÇIKÇA hangi ay, kart, işyeri adı, işlem türü geçiyor? "
                                      "Geçmeyenleri 'yok' diye belirt. Soru TEK bir kategoriye kesin denk geliyor mu "
                                      "(ör. uçak bileti → Seyahat & Konaklama), yoksa kategori belirsiz mi (kahve "
                                      "restoran da market de olabilir → kategori yok)? Sonraki alanları buna göre doldur.")
    query: str = Field(description="Vektör araması için yeniden yazılmış kısa ifade: işyeri/işlem türü kelimeleri "
                                   "(ör. 'taksi yolculuğu Bitaksi Uber'). Ay, tutar ve soru kalıplarını yazma.")
    merchant_names: list[str] = Field(description="YALNIZCA soruda adı açıkça yazılmış işyeri/marka adları, "
                                                  "ekleri atılmış hâliyle (\"Migros'tan\" → 'Migros'). Tür/kategori "
                                                  "kelimelerini (taksi, market) ve tahmin ettiğin adları YAZMA; "
                                                  "soruda isim yoksa boş liste.")
    months: list[str] = Field(description="Soruda geçen EKSTRE ay(lar)ı 'YYYY-MM'. Ay aralığı verilmişse aradaki tüm "
                                          "aylar. Soruda ay yoksa veya tüm dönem soruluyorsa boş liste (tüm veri).")
    category: SearchCategory | None = Field(default=None, description="Yalnızca soru TEK bir kategoriye kesin denk geliyorsa o kategori "
                                                                "(arama motoru bazı Türkçe ifadelerde zayıftır); "
                                                                "emin değilsen null.")
    card: str | None = Field(default=None, description="YALNIZCA soruda bir kartın son 4 hanesi veya bankası "
                                                       "açıkça geçiyorsa o kartın son 4 hanesi; aksi hâlde null.")
    include_debt_payments: bool = Field(description="Varsayılan false. Harcama sorularında ('ne kadar para "
                                                    "harcadım', 'ne kadar ödedim') HER ZAMAN false. YALNIZCA soru "
                                                    "bankaya yapılan kart borcu/ekstre ödemelerini soruyorsa true.")
    asks_amount: bool = Field(description="Soru tutar/toplam hesabı istiyor mu ('ne kadar harcadım')?")


class Judgment(BaseModel):
    id: int = Field(description="Adayın id'si")
    isyeri: str = Field(description="Adayın işyeri adı (karar vermeden önce aynen yaz)")
    relevant: bool = Field(description="Bu aday soruyla GERÇEKTEN ilgili mi?")


class Grade(BaseModel):
    analysis: str = Field(description="Kısaca: soru tam olarak ne arıyor (hangi işyeri/tür, hangi ay/kart)?")
    judgments: list[Judgment] = Field(description="HER aday için, verilen sırayla bir karar.")
    sufficient: bool = Field(description="Seçilen sonuçlar soruyu cevaplamaya yetiyor mu? İlgili işlem veride hiç "
                                         "yoksa ve farklı bir arama bulamayacaksa da true.")
    retry_query: str | None = Field(default=None, description="sufficient=false ise denenecek yeni arama ifadesi.")
    retry_months: list[str] = Field(default_factory=list,
                                    description="Yeni aramanın ay filtresi; boş liste → ay filtresi yok (kaldırılır).")
    retry_category: SearchCategory | None = Field(default=None,
                                                  description="Yeni aramanın kategori filtresi; emin değilsen null "
                                                              "(null → kategori filtresi yok).")
    note: str = Field(description="Kullanıcıya kısa Türkçe not (ör. 'Ekstrelerde X işyerine ait işlem yok; benzer "
                                  "olarak Y işlemleri var.'). RAKAM, TUTAR, TARİH YAZMA. Gerek yoksa boş.")


PLANNER_PROMPT = (
    "Kredi kartı işlemlerinde arama yapacak bir arama planlayıcısısın. Kullanıcının sorusunu anla ve arama "
    "planını çıkar.\n"
    "- Aylar EKSTRE ayıdır (işlem, hangi ayın ekstresinde ise o aya aittir). Yüklü ekstre ayları: {months}. "
    "Yıl verilmeden ay söylenirse ('Ağustos') bu listedeki o ayın en son yılını kullan. Bugün: {today}.\n"
    "- Kategoriler: {categories}.\n"
    "- Kartlar: {cards}.\n"
    "- query: anlamsal arama içindir; işyeri ve işlem türünü anlatan kelimeler yaz, eş anlamlıları ekle. Soruyu "
    "aynen kopyalama; ay, tutar ve 'ne kadar' gibi kalıpları yazma.\n"
    "- '2026-09 ile 2026-11 arası' → months=['2026-09','2026-10','2026-11'].\n"
    "- Soruda geçmeyen filtreyi DOLDURMA: kart yoksa null, ay yoksa months=[], ödemeler sorulmuyorsa include_debt_payments=false.\n"
    "ÖRNEKLER (ay değerleri yüklü aylardan seçilir):\n"
    "1) 'Ağustos ayında Uber'e ne kadar harcadım?' → query='Uber taksi yolculuk ulaşım', merchant_names=['Uber'], "
    "months=[<yüklü aylardaki son Ağustos>], category='Ulaşım & Yakıt', card=null, include_debt_payments=false, "
    "asks_amount=true\n"
    "2) 'Kahve harcamalarım neler?' → query='kahve kahveci kafe', merchant_names=[], months=[], category=null, "
    "card=null, include_debt_payments=false, asks_amount=false\n"
    "3) '5678 kartıyla yaptığım kart borcu ödemeleri' → query='kart borcu ödemesi', merchant_names=[], months=[], "
    "category=null, card='5678', include_debt_payments=true, asks_amount=false\n"
    "Düşünme sürecini yazma; yalnızca istenen JSON'u üret."
)

GRADER_PROMPT = (
    "Kredi kartı işlem aramasının sonuçlarını değerlendiriyorsun (re-rank). Arama motoru soruyla ilgisiz işlemler de "
    "döndürür; görevin yalnızca soruyla GERÇEKTEN ilgili adayları seçmek.\n"
    "- Soru belirli bir işyerini soruyorsa ('Uber') yalnızca o işyerinin işlemleri ilgilidir; benzer işyerleri "
    "(başka taksi şirketi) ilgili DEĞİLDİR — bunu note'ta belirtebilirsin.\n"
    "- Soruda ay/kart/kategori varsa aday 'ekstre_ayi', 'kart', 'kategori' alanları buna uymalı.\n"
    "- Yüklü ekstre ayları: {months}. Yeni aramada yalnızca bu ayları kullanabilirsin; retry_months=[] ay "
    "filtresini kaldırır, retry_category=null kategori filtresini kaldırır.\n"
    "- Kart borcu ödemeleri (tür 'odeme') harcama değildir; soru ödemeyi sormuyorsa ilgisizdir.\n"
    "- Her aday için judgments'a bir karar yaz (önce işyeri adını, sonra relevant). İlgili aday yoksa hepsi false. Veride olmayabileceğini düşünüyorsan ve farklı bir ifade/filtre "
    "(ör. ay filtresini kaldırmak, eş anlamlı kelime) işe yarayabilirse sufficient=false ve retry_* alanlarını ver; "
    "aynı aramayı tekrarlama.\n"
    "- note: kullanıcıya hitap eden kısa Türkçe sonuç notu (ne bulundu / ne yok). Arama sürecini, filtreleri, "
    "yeniden aramayı anlatma; rakam/tutar/tarih YAZMA.\n"
    "Düşünme sürecini yazma; yalnızca istenen JSON'u üret."
)


NO_THINK = "/no_think"  # Qwen3: gizli düşünmeyi kapatır; akıl yürütme şemadaki görünür `analysis` alanında yapılır


def _structured(schema: type[BaseModel], max_tokens: int) -> Callable[[list[tuple[str, str]]], Any]:
    def call(messages: list[tuple[str, str]]):
        from app.llm import get_chat_model

        role, text = messages[-1]
        messages = [*messages[:-1], (role, f"{text}\n{NO_THINK}")]
        return get_chat_model(max_tokens=max_tokens).with_structured_output(schema, method="json_schema").invoke(messages)

    return call


def _one_of(values: list[str], fallback: str) -> str:
    return "^(" + "|".join(re.escape(v) for v in values) + ")$" if values else fallback


def constrained_schemas(months: list[str], card_last4: list[str]) -> tuple[type[SearchPlan], type[Grade]]:
    """Ay ve kart alanlarını yalnızca veride olan değerlere izin verecek şekilde daraltır: model veride olmayan
    bir ay (ör. 2023-08) veya birden çok kartı tek alana yazamaz."""
    month_re, card_re = _one_of(months, MONTH_PATTERN), _one_of(card_last4, r"^\d{4}$")
    Month = Annotated[str, Field(pattern=month_re)]
    plan = create_model(
        "SearchPlan", __base__=SearchPlan,
        months=(list[Month], Field(description=SearchPlan.model_fields["months"].description)),
        card=(str | None, Field(default=None, pattern=card_re, description=SearchPlan.model_fields["card"].description)))
    grade = create_model(
        "Grade", __base__=Grade,
        retry_months=(list[Month], Field(default_factory=list,
                                         description=Grade.model_fields["retry_months"].description)))
    return plan, grade


class SearchState(TypedDict, total=False):
    question: str
    plan: SearchPlan
    current: dict            # bu turun arama parametreleri
    tried: list[dict]        # denenen aramalar
    candidates: dict[int, dict]
    grade: Grade
    attempts: int


@dataclass
class SearchResult:
    question: str
    results: list[dict]
    note: str = ""
    plan: SearchPlan | None = None
    searches: list[dict] = field(default_factory=list)
    candidates_seen: int = 0

    def to_tool_output(self) -> dict:
        keep = ("id", "date", "month", "bank", "card", "merchant", "description", "category", "type", "amount")
        data = {
            "results": [{k: r.get(k) for k in keep} for r in self.results],
            "note": self.note, "searches": self.searches, "candidates_seen": self.candidates_seen,
            "contract": "Bu araç işlem BULUR, toplam/tutar HESAPLAMAZ. Toplam/tutar için ask_analyst'e işyeri ve "
                        "dönemle sor; tek bir işlemin tutarını toplam diye sunma.",
        }
        return {"ok": True, "data": data}


def _candidate_view(hit: dict) -> dict:
    """Değerlendiriciye gösterilen aday (tutar dahil; değerlendirici rakam yazmaz, yalnızca id seçer)."""
    return {"id": hit["id"], "tarih": hit["date"], "ekstre_ayi": hit["month"], "isyeri": hit["merchant"],
            "aciklama": hit["description"], "kategori": hit["category"] or "-", "tur": hit["type"],
            "kart": hit["card"], "tutar": hit["amount"]}


class SearchAgent:
    def __init__(self, index: TransactionIndex, months: list[str], cards: list[tuple[str, str]],
                 planner: Callable | None = None, grader: Callable | None = None, today: date | None = None) -> None:
        """cards: (banka, son 4 hane) listesi. planner/grader verilmezse yerel LLM kullanılır; şemalar veride
        olan aylar ve kartlarla sınırlandırılır (LM Studio json_schema pattern'i gramer olarak uygular)."""
        self.index = index
        self.months = months
        self.cards = cards
        plan_schema, grade_schema = constrained_schemas(months, [c[1] for c in cards])
        self.planner = planner or _structured(plan_schema, 2000)
        self.grader = grader or _structured(grade_schema, 3000)
        self.today = today or date.today()
        self.graph = self._build()

    @classmethod
    def from_repo(cls, repo, index: TransactionIndex, **kwargs) -> SearchAgent:
        from app.tools.sql_queries import Analytics

        cov = Analytics(repo).data_coverage()["data"]
        cards = [(c["bank"], c["card"]) for c in cov["cards"]]
        return cls(index, cov["months"], cards, **kwargs)

    # ------------------------------------------------------------ düğümler
    def _plan(self, state: SearchState) -> dict:
        system = PLANNER_PROMPT.format(months=", ".join(self.months) or "yok", today=self.today.isoformat(),
                                       categories=", ".join(c.value for c in Category),
                                       cards=", ".join(f"{b} (son 4 hane {c})" for b, c in self.cards) or "-")
        plan: SearchPlan = self.planner([("system", system), ("user", state["question"])])
        log.info("arama planı: %s", plan.model_dump(mode="json"))
        trace.emit(trace.SEARCH, f"Plan: {plan.analysis}")
        current = {"query": plan.query, "names": plan.merchant_names, "months": sorted(set(plan.months)),
                   "category": plan.category.value if plan.category else None, "card": plan.card,
                   "include_debt_payments": plan.include_debt_payments}
        return {"plan": plan, "current": current, "tried": [], "candidates": {}, "attempts": 0}

    def _retrieve(self, state: SearchState) -> dict:
        p = state["current"]
        filters = dict(month=p["months"], card=p["card"], category=p["category"], include_payments=p["include_debt_payments"])
        hits = self.index.search(p["query"], k=VECTOR_CANDIDATES, max_per_merchant=None, **filters)["data"]["results"]
        if p["names"]:
            hits += self.index.name_matches(p["names"], **filters)["data"]["results"]
        candidates = dict(state["candidates"])
        for h in hits:
            candidates.setdefault(h["id"], h)
        log.info("getirme %d: %s → %d yeni aday", state["attempts"] + 1, p, len(candidates) - len(state["candidates"]))
        filters = ", ".join(f"{k}: {v}" for k, v in (("ay", ", ".join(p["months"])), ("kategori", p["category"]),
                                                       ("kart", p["card"]), ("işyeri", ", ".join(p["names"]))) if v)
        trace.emit(trace.SEARCH, f"“{p['query']}” diye arıyorum" + (f" ({filters})" if filters else "")
                   + f" → {len(candidates) - len(state['candidates'])} yeni aday.")
        return {"candidates": candidates, "tried": state["tried"] + [p], "attempts": state["attempts"] + 1}

    def _grade(self, state: SearchState) -> dict:
        views = [_candidate_view(h) for h in state["candidates"].values()]
        user = (f"SORU: {state['question']}\n"
                f"DENENEN ARAMALAR: {json.dumps(state['tried'], ensure_ascii=False)}\n"
                f"ADAYLAR ({len(views)}):\n" + "\n".join(json.dumps(v, ensure_ascii=False) for v in views))
        system = GRADER_PROMPT.format(months=", ".join(self.months) or "yok")
        grade: Grade = self.grader([("system", system), ("user", user)])
        relevant = [j for j in grade.judgments if j.relevant]
        log.info("değerlendirme: ilgili=%s yeterli=%s yeni_arama=%s", [j.id for j in relevant], grade.sufficient,
                 grade.retry_query)
        trace.emit(trace.SEARCH, f"Adayları tek tek değerlendirdim: {grade.analysis} → {len(relevant)} ilgili, "
                                 f"{len(grade.judgments) - len(relevant)} ilgisiz elendi.")
        return {"grade": grade}

    def _next_search(self, state: SearchState) -> dict:
        g = state["grade"]
        return dict(state["current"], query=g.retry_query, months=sorted(set(g.retry_months)),
                    category=g.retry_category.value if g.retry_category else None)

    def _route(self, state: SearchState) -> str:
        g = state["grade"]
        if g.sufficient or not g.retry_query or state["attempts"] > MAX_RETRIES:
            return "done"
        if self._next_search(state) in state["tried"]:  # döngü koruması: aynı arama yeni aday getirmez
            return "done"
        return "retry"

    def _retry(self, state: SearchState) -> dict:
        trace.emit(trace.SEARCH, "Sonuç yetersiz; aramayı farklı ifade/filtreyle yeniden deniyorum.")
        return {"current": self._next_search(state)}

    def _build(self):
        g = StateGraph(SearchState)
        g.add_node("plan", self._plan)
        g.add_node("retrieve", self._retrieve)
        g.add_node("grade", self._grade)
        g.add_node("retry", self._retry)
        g.add_edge(START, "plan")
        g.add_edge("plan", "retrieve")
        g.add_edge("retrieve", "grade")
        g.add_conditional_edges("grade", self._route, {"retry": "retry", "done": END})
        g.add_edge("retry", "retrieve")
        return g.compile()

    # ------------------------------------------------------------ giriş
    def search(self, question: str) -> SearchResult:
        state = self.graph.invoke({"question": question})
        candidates, grade = state["candidates"], state["grade"]
        seen: set[int] = set()
        results = []
        for txn_id in (j.id for j in grade.judgments if j.relevant):  # uydurma/tekrarlı id'ler atılır
            if txn_id in candidates and txn_id not in seen:
                seen.add(txn_id)
                results.append(candidates[txn_id])
        note = grade.note.strip()
        if note and find_unverified_numbers(note, [question, list(candidates.values())]):
            log.info("not rakam içerdiği için atıldı: %s", note)
            note = ""
        return SearchResult(question, results, note, state["plan"], state["tried"], len(candidates))
