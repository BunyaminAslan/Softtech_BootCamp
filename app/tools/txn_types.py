"""Ham açıklama ve işaretten işlem tipini belirleyen deterministik kurallar."""

from __future__ import annotations

from decimal import Decimal

from app.models import TxnType

_TR_MAP = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")


def ascii_upper(text: str) -> str:
    """Türkçe karakterleri sadeleştirip büyük harfe çevirir (eşleştirme için)."""
    return text.translate(_TR_MAP).upper()


PAYMENT_KEYWORDS = ("ODEME", "TESEKKUR", "BORC ODEME")
FEE_KEYWORDS = ("KART UCRETI", "AIDAT", "BSMV", "KKDF", "UCRETI", "UCRET")
INTEREST_KEYWORDS = ("FAIZ",)
CASH_ADVANCE_KEYWORDS = ("NAKIT AVANS",)
# Ekstre erteleme / bölme (borç yapılandırma) anaparası — harcama değildir
RESTRUCTURE_KEYWORDS = ("ERTELENEN EKSTRE", "EKSTRE BOLDUR", "EKSTRE ERTELEME", "BORC YAPILANDIRMA")


def classify_txn_type(raw_description: str, signed_amount: Decimal) -> TxnType:
    desc = ascii_upper(raw_description)
    if signed_amount < 0:
        if any(k in desc for k in PAYMENT_KEYWORDS) and "IADE" not in desc:
            return TxnType.PAYMENT
        return TxnType.REFUND
    if any(k in desc for k in INTEREST_KEYWORDS):
        return TxnType.INTEREST
    if any(k in desc for k in RESTRUCTURE_KEYWORDS):
        return TxnType.DEBT_RESTRUCTURE
    if any(k in desc for k in CASH_ADVANCE_KEYWORDS) and not any(k in desc for k in FEE_KEYWORDS):
        return TxnType.CASH_ADVANCE
    if any(k in desc for k in FEE_KEYWORDS):
        return TxnType.FEE
    return TxnType.SPEND
