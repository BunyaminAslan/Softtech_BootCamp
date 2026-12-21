"""Pydantic şemaları: ekstre, işlem ve kategorizasyon veri modelleri.

İşaret kuralı: borç yaratan işlemler (harcama, ücret, faiz, nakit avans) pozitif,
alacak işlemleri (ödeme, iade) negatif tutulur. Böylece doğrulama formülü:
    önceki dönem borcu + Σ(işaretli tutarlar) = dönem borcu
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, Field, field_validator, model_validator


class TxnType(str, Enum):
    SPEND = "harcama"
    PAYMENT = "odeme"
    REFUND = "iade"
    FEE = "ucret"
    INTEREST = "faiz"
    CASH_ADVANCE = "nakit_avans"
    # Borç yapılandırma (ekstre erteleme/bölme anaparası): doğrulama toplamına girer,
    # harcama ve kart maliyeti sayılmaz. Faiz/vergi kısımları ayrı faiz/ucret işlemidir.
    DEBT_RESTRUCTURE = "borc_yapilandirma"


CREDIT_TYPES = frozenset({TxnType.PAYMENT, TxnType.REFUND})


class Category(str, Enum):
    GROCERY = "Market"
    FOOD = "Yemek & Restoran"
    TRANSPORT = "Ulaşım & Yakıt"
    CLOTHING = "Giyim"
    ELECTRONICS = "Elektronik"
    BILLS = "Faturalar"
    SUBSCRIPTION = "Abonelik & Dijital"
    HEALTH = "Sağlık"
    EDUCATION = "Eğitim"
    ENTERTAINMENT = "Eğlence & Hobi"
    TRAVEL = "Seyahat & Konaklama"
    HOME = "Ev & Yaşam"
    PERSONAL_CARE = "Kişisel Bakım"
    CARD_COSTS = "Kart Maliyetleri"
    OTHER = "Diğer"


class CategorySource(str, Enum):
    RULE = "kural"
    CACHE = "onbellek"
    LLM = "llm"
    USER = "kullanici"
    SYSTEM = "sistem"  # işlem tipinden doğrudan atanan (örn. faiz → Kart Maliyetleri)


class Transaction(BaseModel):
    txn_date: date
    raw_description: str
    amount: Decimal
    currency: str = "TRY"
    txn_type: TxnType
    installment_no: int | None = None
    installment_total: int | None = None
    accounting_month: str | None = Field(default=None, description="YYYY-MM, analizde esas alınan ay")
    card_last4: str | None = Field(default=None, description="Ek kart işlemi ise o kartın son 4 hanesi; "
                                   "None → ekstrenin kartı")
    bank_category: str | None = Field(default=None, description="Bankanın ekstrede verdiği kategori başlığı "
                                      "(örn. 'Süpermarket'); kategorilendirmede LLM'e ipucu")

    merchant: str | None = None
    category: Category | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    category_source: CategorySource | None = None

    @model_validator(mode="after")
    def _check_sign_and_installment(self) -> "Transaction":
        if self.txn_type in CREDIT_TYPES and self.amount > 0:
            raise ValueError(f"{self.txn_type.value} tutarı negatif olmalı: {self.amount}")
        if self.txn_type not in CREDIT_TYPES and self.amount < 0:
            raise ValueError(f"{self.txn_type.value} tutarı pozitif olmalı: {self.amount}")
        if (self.installment_no is None) != (self.installment_total is None):
            raise ValueError("taksit_no ve taksit_toplam birlikte verilmeli")
        if self.installment_no is not None and not 1 <= self.installment_no <= self.installment_total:
            raise ValueError("geçersiz taksit bilgisi")
        return self

    @property
    def is_installment(self) -> bool:
        return self.installment_no is not None


class Statement(BaseModel):
    bank: str
    card_last4: str
    period_start: date
    period_end: date
    cut_off_date: date
    due_date: date
    previous_balance: Decimal
    total_debt: Decimal
    min_payment: Decimal
    file_hash: str | None = None

    @field_validator("card_last4")
    @classmethod
    def _last4(cls, value: str) -> str:
        if len(value) != 4 or not value.isdigit():
            raise ValueError("kartın son 4 hanesi 4 rakam olmalı")
        return value


class ValidationResult(BaseModel):
    ok: bool
    expected_total: Decimal
    computed_total: Decimal

    @property
    def difference(self) -> Decimal:
        return self.computed_total - self.expected_total


class ParsedStatement(BaseModel):
    statement: Statement
    transactions: list[Transaction]
    validation: ValidationResult | None = None
    strategy: str = "template"  # template | llm

    @property
    def verified(self) -> bool:
        return bool(self.validation and self.validation.ok)


def add_months(year: int, month: int, n: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + n
    return total // 12, total % 12 + 1


def accounting_month(txn: Transaction, statement: Statement | None = None) -> str:
    """Bir işlemin analizde hangi aya sayılacağını belirler (BR-04, karar 2026-12-13, T-01'in yerine).

    Ekstre bir aya aittir: hesap kesim tarihinin ayı. Ekstredeki tüm işlemler (taksitler dahil,
    önceki aydan sarkan günler dahil) o ayın gideri sayılır. Ekstre bilinmiyorsa işlem tarihinin ayı.
    """
    d = statement.cut_off_date if statement is not None else txn.txn_date
    return f"{d.year:04d}-{d.month:02d}"
