"""Kategorizasyon agent'ı (doc.md §9.2).

Sıra (FR-10): kullanıcı kuralı → merchant önbelleği → LLM.
- Ödeme ve nakit avans: kategori yok (FR-13).  Ücret/faiz: "Kart Maliyetleri" (BR-05).
- İade: aynı merchant'ın kategorisini alır (BR-02); harcamayla aynı yoldan geçer.
- LLM güveni eşiğin altındaysa merchant kullanıcıya sorulur (FR-11). Sorular merchant başına
  tekil ve tüm ekstreler için tek seferde toplanır (FR-14).
- Kullanıcı cevabı `rules` tablosuna yazılır (FR-12); soruyu atlarsa "Diğer" atanır.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import NamedTuple

from pydantic import BaseModel, Field, ValidationError

from app.config import get_settings
from app.db.repository import Repository
from app.models import Category, CategorySource, ParsedStatement, Transaction, TxnType
from app.tools.merchant import display_name, normalize_merchant

log = logging.getLogger(__name__)

BATCH_SIZE = 15
NO_CATEGORY_TYPES = {TxnType.PAYMENT, TxnType.CASH_ADVANCE, TxnType.DEBT_RESTRUCTURE}
CARD_COST_TYPES = {TxnType.FEE, TxnType.INTEREST}


# ---------------------------------------------------------------- şemalar
class MerchantSample(BaseModel):
    merchant: str
    examples: list[str]  # ham açıklama örnekleri
    amounts: list[str]
    bank_categories: list[str] = []  # bankanın ekstrede verdiği kategori başlıkları (ipucu)


class MerchantCategory(BaseModel):
    merchant: str
    category: Category
    confidence: float = Field(ge=0, le=1)


class CategoryBatch(BaseModel):
    items: list[MerchantCategory]


@dataclass
class Question:
    merchant: str
    display: str
    examples: list[tuple[str, str, str]]  # (tarih, ham açıklama, tutar)
    suggestion: Category | None
    confidence: float

    def to_dict(self) -> dict:
        return {
            "merchant": self.merchant, "display": self.display, "examples": self.examples,
            "suggestion": self.suggestion.value if self.suggestion else None,
            "confidence": self.confidence,
        }


@dataclass
class CategorizationResult:
    statements: list[ParsedStatement]
    questions: list[Question] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)


class SampleRow(NamedTuple):
    """Bir merchant'a ait örnek işlem (ekstreden veya DB'den)."""
    txn_date: date
    raw_description: str
    amount: Decimal
    bank_category: str | None = None


Decision = tuple[Category, float, CategorySource]

# (merchant örnekleri) → kararlar. Varsayılan LLM ile; testlerde sahte fonksiyon verilir.
LlmCategorizer = Callable[[list[MerchantSample]], list[MerchantCategory]]


# ---------------------------------------------------------------- LLM
CATEGORY_GUIDE = {
    Category.GROCERY: "süpermarket, market zinciri, manav",
    Category.FOOD: "restoran, kafe, yemek siparişi, fast food",
    Category.TRANSPORT: "akaryakıt, taksi, toplu taşıma kartı, otopark",
    Category.CLOTHING: "giyim, ayakkabı, moda e-ticaret",
    Category.ELECTRONICS: "elektronik mağazası, telefon, bilgisayar",
    Category.BILLS: "elektrik, su, doğalgaz, telefon/internet faturası",
    Category.SUBSCRIPTION: "dijital platform ve uygulama üyelikleri (video, müzik, bulut)",
    Category.HEALTH: "eczane, hastane, klinik",
    Category.EDUCATION: "kurs, eğitim platformu, okul, kitap",
    Category.ENTERTAINMENT: "sinema, oyun, konser, spor salonu, hobi",
    Category.TRAVEL: "havayolu, otel, konaklama, seyahat acentesi",
    Category.HOME: "mobilya, ev gereçleri, yapı market",
    Category.PERSONAL_CARE: "kozmetik, kişisel bakım, kuaför",
    Category.OTHER: "hiçbirine uymayan",
}
SPEND_CATEGORIES = [c for c in Category if c is not Category.CARD_COSTS]

SYSTEM_PROMPT = (
    "Sen bir kredi kartı harcama kategorizasyon uzmanısın. Her işyeri (merchant) için tek bir "
    "kategori ve 0-1 arası güven değeri döndür.\n"
    "Kategoriler:\n"
    + "\n".join(f"- {c.value}: {CATEGORY_GUIDE[c]}" for c in SPEND_CATEGORIES)
    + "\n\nGüven kuralları:\n"
    "- İşyerini tanıyorsan ve kategori açıksa 0.85 veya üzeri ver.\n"
    "- Açıklama yalnızca bir ödeme aracısı (HEPSIPAY*, IYZICO*, PAYTR* vb.) ve anlamı belirsiz bir "
    "işyeri adı içeriyorsa, ya da işyerini tanımıyorsan 0.5'in altında ver ve en olası kategoriyi seç.\n"
    "- Tahmin yürütme; emin değilsen güveni düşük tut.\n"
    "- bank_categories doluysa bu, bankanın ekstrede verdiği kategori başlığıdır (örn. 'Süpermarket', "
    "'Cafe & Restaurant', 'Akaryakıt'). Ek bilgi olarak kullan: işyeri adı belirsizse bu başlığa uyan "
    "kategoriyi seçip güveni artırabilirsin; ama başlık bazen hatalıdır, işyeri adı açıkça başka "
    "kategoriyi gösteriyorsa ada güven.\n"
    "Girdideki her merchant için, merchant alanını girdideki ile birebir aynı yazarak bir sonuç döndür."
)


def llm_categorize(samples: list[MerchantSample]) -> list[MerchantCategory]:
    from app.llm import get_chat_model

    model = get_chat_model().with_structured_output(CategoryBatch, method="json_schema")
    payload = [s.model_dump() for s in samples]
    result = model.invoke([
        ("system", SYSTEM_PROMPT),
        ("user", "İşyerleri:\n" + json.dumps(payload, ensure_ascii=False, indent=1)),
    ])
    return result.items


# ---------------------------------------------------------------- agent
class CategorizerAgent:
    def __init__(self, repo: Repository, llm: LlmCategorizer | None = llm_categorize,
                 threshold: float | None = None) -> None:
        self.repo = repo
        self.llm = llm
        self.threshold = threshold if threshold is not None else get_settings().category_confidence_threshold

    def decide_merchants(self, rows: dict[str, list[SampleRow]]) -> tuple[dict[str, Decision], list[Question]]:
        """Merchant başına karar: kural → önbellek → LLM. Eşik altı LLM kararları soru olur.

        Hem yükleme akışı hem `finans kurallar` (yeniden kategorizasyon) bunu kullanır.
        """
        decisions: dict[str, Decision] = {}
        pending: dict[str, list[SampleRow]] = {}
        for merchant, samples in rows.items():
            if rule := self.repo.find_rule(merchant):
                decisions[merchant] = (Category(rule["category"]), 1.0, CategorySource.RULE)
            elif cached := self.repo.get_cached_category(merchant):
                decisions[merchant] = (Category(cached), 1.0, CategorySource.CACHE)
            else:
                pending[merchant] = samples

        questions: list[Question] = []
        llm_results = self._ask_llm(pending) if pending else {}
        for merchant, samples in pending.items():
            category, confidence = llm_results.get(merchant, (Category.OTHER, 0.0))
            decisions[merchant] = (category, confidence, CategorySource.LLM)
            if confidence >= self.threshold:
                self.repo.cache_category(merchant, category.value)
            else:
                questions.append(Question(
                    merchant=merchant, display=display_name(merchant),
                    examples=[(r.txn_date.strftime("%d.%m.%Y"), r.raw_description, f"{r.amount:.2f}")
                              for r in samples[:3]],
                    suggestion=category, confidence=confidence,
                ))
        return decisions, questions

    def run(self, statements: list[ParsedStatement]) -> CategorizationResult:
        stats = {"sistem": 0, "kural": 0, "onbellek": 0, "llm": 0, "soru": 0}

        # 1) Kategorize edilecek işlemleri merchant'a göre grupla
        rows: dict[str, list[SampleRow]] = {}
        for parsed in statements:
            for txn in parsed.transactions:
                if txn.txn_type in NO_CATEGORY_TYPES or txn.txn_type in CARD_COST_TYPES:
                    continue
                rows.setdefault(normalize_merchant(txn.raw_description), []).append(
                    SampleRow(txn.txn_date, txn.raw_description, txn.amount, txn.bank_category))

        # 2) Merchant kararları (kural → önbellek → LLM)
        decisions, questions = self.decide_merchants(rows)

        # 3) Kararları işlemlere uygula
        out: list[ParsedStatement] = []
        for parsed in statements:
            new_txns = []
            for txn in parsed.transactions:
                if txn.txn_type in NO_CATEGORY_TYPES:
                    new_txns.append(txn.model_copy(update={
                        "merchant": None, "category": None, "confidence": None,
                        "category_source": CategorySource.SYSTEM}))
                    stats["sistem"] += 1
                elif txn.txn_type in CARD_COST_TYPES:
                    new_txns.append(txn.model_copy(update={
                        "merchant": None, "category": Category.CARD_COSTS, "confidence": 1.0,
                        "category_source": CategorySource.SYSTEM}))
                    stats["sistem"] += 1
                else:
                    merchant = normalize_merchant(txn.raw_description)
                    category, confidence, source = decisions[merchant]
                    new_txns.append(txn.model_copy(update={
                        "merchant": merchant, "category": category, "confidence": confidence,
                        "category_source": source}))
                    stats[source.value] += 1
            out.append(parsed.model_copy(update={"transactions": new_txns}))
        stats["soru"] = len(questions)
        log.info("kategorizasyon: %s", stats)
        return CategorizationResult(statements=out, questions=questions, stats=stats)

    def _ask_llm(self, pending: dict[str, list[SampleRow]]) -> dict[str, tuple[Category, float]]:
        if self.llm is None:
            return {}
        samples = [
            MerchantSample(
                merchant=m,
                examples=sorted({r.raw_description for r in rows})[:3],
                amounts=[f"{r.amount:.2f}" for r in rows[:3]],
                bank_categories=sorted({r.bank_category for r in rows if r.bank_category}),
            )
            for m, rows in pending.items()
        ]
        results: dict[str, tuple[Category, float]] = {}
        for i in range(0, len(samples), BATCH_SIZE):
            batch = samples[i:i + BATCH_SIZE]
            for attempt in (1, 2):  # §9.2: geçersiz/eksik çıktıda 1 kez yeniden dene
                todo = [s for s in batch if s.merchant not in results]
                if not todo:
                    break
                try:
                    items = self.llm(todo)
                except (ValidationError, ValueError) as exc:
                    log.warning("LLM kategorizasyon çıktısı geçersiz (deneme %d): %s", attempt, exc)
                    continue
                wanted = {s.merchant for s in todo}
                for item in items:
                    if item.merchant in wanted and item.category is not Category.CARD_COSTS:
                        results[item.merchant] = (item.category, item.confidence)
        return results

    def apply_answers(self, statements: list[ParsedStatement],
                      answers: dict[str, str | None]) -> list[ParsedStatement]:
        """Kullanıcı cevaplarını uygular. Cevap verilenler kural olur; atlananlar 'Diğer'."""
        for merchant, category in answers.items():
            if category:
                self.repo.save_rule(merchant, category, source="kullanici")
        out = []
        for parsed in statements:
            txns = []
            for txn in parsed.transactions:
                if txn.merchant in answers:
                    category = answers[txn.merchant]
                    txn = txn.model_copy(update={
                        "category": Category(category) if category else Category.OTHER,
                        "confidence": 1.0 if category else 0.0,
                        "category_source": CategorySource.USER if category else CategorySource.SYSTEM,
                    })
                txns.append(txn)
            out.append(parsed.model_copy(update={"transactions": txns}))
        return out
