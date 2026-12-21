"""Tanınmayan banka formatları için LLM ile ekstre çıkarma (doc.md §9.1, `llm_extract`).

Girdi her zaman PII maskelenmiş metindir. Çıktı Pydantic şemasına zorlanır, ardından
deterministik dönüşüm ve Ingestion agent'taki toplam doğrulamasından geçer.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

from app.models import Statement, Transaction
from app.tools.txn_types import classify_txn_type

MAX_OUTPUT_TOKENS = 8000


def to_decimal(value: str) -> Decimal:
    """LLM'in metinden aynen kopyaladığı tutarı Decimal'e çevirir: "1.234,56", "1,234.56",
    "2.340,00 TL", "−150" gibi biçimleri tanır (Türk ve ABD ayırıcıları)."""
    import re

    text = str(value).strip().replace("\u2212", "-").replace("\u00a0", "").replace(" ", "")
    negative = text.startswith("-") or text.endswith("-") or (text.startswith("(") and text.endswith(")"))
    text = re.sub(r"[^0-9.,]", "", text)
    if not text or not re.search(r"\d", text):
        raise ValueError(f"tutar okunamadı: {value!r}")
    if "," in text and "." in text:
        decimal_sep = "," if text.rfind(",") > text.rfind(".") else "."
    elif "," in text:
        decimal_sep = "" if len(text.rsplit(",", 1)[1]) == 3 else ","  # "1,234" binlik, "150,5" ondalık
    elif text.count(".") > 1:
        decimal_sep = ""  # 1.234.567 → binlik
    else:
        decimal_sep = "."
    thousands = {",", "."} - {decimal_sep}
    for t in thousands:
        text = text.replace(t, "")
    if decimal_sep == ",":
        text = text.replace(",", ".")
    result = Decimal(text)
    return -result if negative else result


# Tutarlar metinde yazdığı gibi kopyalanır ("2.150,00", "1,234.56"); sayıya çevirmeyi kod yapar (to_decimal).
# Model biçim çevirirken hata yapıyor (Qwen3-14B "2.150,00" → "2.15"). Desen LM Studio'da dilbilgisi olarak
# uygulanır → "value_not_provided" gibi yer tutucu yazılamaz.
AMOUNT_PATTERN = r"^-?[0-9][0-9.,]*$"
AMOUNT_HELP = "Metinde yazdığı gibi kopyala (ör. 2.150,00 veya 1,234.56), para birimi yazma"

class ExtractedTxn(BaseModel):
    date: str = Field(description="İşlem tarihi, YYYY-MM-DD")
    description: str = Field(description="Ekstredeki açıklama, olduğu gibi")
    amount: str = Field(pattern=AMOUNT_PATTERN,
                        description=AMOUNT_HELP + ". Borç pozitif; ödeme/iade (alacak) satırında başına - koy. Örn: -2.150,00")
    installment_no: int | None = Field(default=None, description="Taksitliyse kaçıncı taksit")
    installment_total: int | None = Field(default=None, description="Taksitliyse toplam taksit sayısı")


class ExtractedStatement(BaseModel):
    bank: str
    card_last4: str = Field(description="Kart numarasının son 4 hanesi")
    period_start: str = Field(description="YYYY-MM-DD")
    period_end: str = Field(description="YYYY-MM-DD")
    cut_off_date: str = Field(description="Hesap kesim tarihi, YYYY-MM-DD")
    due_date: str = Field(description="Son ödeme tarihi, YYYY-MM-DD")
    previous_balance: str = Field(pattern=AMOUNT_PATTERN, description="Önceki dönem borcu / devreden bakiye. " + AMOUNT_HELP)
    total_debt: str = Field(pattern=AMOUNT_PATTERN, description="Bu dönem toplam borç. " + AMOUNT_HELP)
    min_payment: str = Field(pattern=AMOUNT_PATTERN, description="Asgari ödeme. " + AMOUNT_HELP)
    transactions: list[ExtractedTxn]


SYSTEM_PROMPT = (
    "Sen kredi kartı ekstrelerinden yapılandırılmış veri çıkaran bir asistansın. Metin kişisel "
    "bilgileri maskelenmiş bir ekstredir. Kurallar:\n"
    "- Yalnızca metinde yazanı çıkar; hiçbir değer uydurma, hesaplama yapma.\n"
    "- Üst bilgideki (dönem, borç, asgari ödeme vb.) satırlar işlem değildir.\n"
    "- Her işlem satırını eksiksiz al; hiçbirini atlama ya da birleştirme.\n"
    "- Tutarları metinde yazdığı gibi rakam ve ayırıcılarıyla kopyala (biçimini değiştirme, para birimini "
    "yazma). Borç (harcama, ücret, faiz, nakit avans) pozitif; ödeme ve iade gibi alacak satırlarının "
    "başına - koy.\n"
    "- Tarihler YYYY-MM-DD. Ay adı yazıyorsa sayıya çevir; yıl yoksa ekstre döneminden çıkar.\n"
    "- Taksit bilgisi (örn. 2/6) varsa installment_no ve installment_total alanlarına yaz, "
    "açıklamadan çıkar."
)

RETRY_HINT = (
    "\n\nÖNEMLİ: Önceki denemede çıkarılan işlemlerin toplamı ekstre borcuyla tutmadı. "
    "Tüm işlem satırlarını tek tek kontrol et, eksik satır bırakma ve alacak satırlarının negatif "
    "olduğundan emin ol."
)


def to_domain(data: ExtractedStatement) -> tuple[Statement, list[Transaction]]:
    statement = Statement(
        bank=data.bank.strip() or "Bilinmeyen Banka",
        card_last4=data.card_last4.strip()[-4:],
        period_start=date.fromisoformat(data.period_start),
        period_end=date.fromisoformat(data.period_end),
        cut_off_date=date.fromisoformat(data.cut_off_date),
        due_date=date.fromisoformat(data.due_date),
        previous_balance=to_decimal(data.previous_balance),
        total_debt=to_decimal(data.total_debt),
        min_payment=to_decimal(data.min_payment),
    )
    transactions = []
    for t in data.transactions:
        amount = to_decimal(t.amount)
        desc = " ".join(t.description.split())
        has_inst = t.installment_no is not None and t.installment_total is not None
        transactions.append(Transaction(
            txn_date=date.fromisoformat(t.date),
            raw_description=desc,
            amount=amount,
            txn_type=classify_txn_type(desc, amount),
            installment_no=t.installment_no if has_inst else None,
            installment_total=t.installment_total if has_inst else None,
        ))
    return statement, transactions


def llm_extract(masked_text: str, attempt: int = 1) -> tuple[Statement, list[Transaction]]:
    from app.llm import get_chat_model

    model = get_chat_model(max_tokens=MAX_OUTPUT_TOKENS).with_structured_output(
        ExtractedStatement, method="json_schema"
    )
    system = SYSTEM_PROMPT + (RETRY_HINT if attempt > 1 else "")
    data = model.invoke([("system", system), ("user", f"EKSTRE METNİ:\n{masked_text}")])
    return to_domain(data)
