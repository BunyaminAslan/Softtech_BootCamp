"""Merchant normalizasyonu (FR-09).

Ham açıklamadan gruplamada kullanılacak kanonik merchant anahtarı üretir:
    "YS*YEMEKSEPETI IST 34"  → "YEMEKSEPETI"
    "IADE HEPSIPAY*TRENDYOL" → "TRENDYOL"
    "MIGROS TICARET A.S."    → "MIGROS"
Aynı işyerinin farklı satırları aynı anahtara düşmeli; kural, önbellek ve abonelik
tespiti bu anahtarla çalışır.
"""

from __future__ import annotations

import re

from app.tools.txn_types import ascii_upper

# Ödeme aracısı önekleri: "ARACI*İŞYERİ"
PAYMENT_PREFIXES = ("YS", "HEPSIPAY", "IYZICO", "PAYTR", "PAYU", "PARAM", "SIPAY", "PAPARA", "SQ", "PP")
PREFIX_RE = re.compile(rf"^(?:{'|'.join(PAYMENT_PREFIXES)})\s*\*\s*")
REFUND_RE = re.compile(r"^(?:IADE|IPTAL|IADE-)\s*[-:]?\s*")

# Sondan atılacak kelimeler: şehir/semt, şirket türü, genel ekler
LOCATION_WORDS = {
    "IST", "ISTANBUL", "ANKARA", "ANK", "IZMIR", "IZM", "BURSA", "ANTALYA", "TR", "TURKEY", "TURKIYE",
    "KADIKOY", "ATASEHIR", "BAYRAMPASA", "NISANTASI", "BESIKTAS", "SISLI", "USKUDAR", "MALTEPE",
    "BAKIRKOY", "BEYOGLU", "CANKAYA", "KONAK", "UMRANIYE", "KARTAL", "PENDIK", "SARIYER",
}
LEGAL_WORDS = {
    "A.S.", "A.S", "AS", "A.Ş.", "LTD", "LTD.", "STI", "STI.", "SAN", "SAN.", "TIC", "TIC.", "TICARET",
    "MAGAZA", "MAGAZALAR", "MAGAZACILIK", "BIRLESIK", "VE", "SUBE", "SB",
}
TRAILING_STOP = LOCATION_WORDS | LEGAL_WORDS
DOMAIN_RE = re.compile(r"\.(?:COM(?:\.TR)?|NET|ORG|IO|TR)\b")


def _is_code(token: str) -> bool:
    """Şube/terminal kodu gibi görünen token: '0042', '34', 'P1A2B3'."""
    if token.isdigit():
        return True
    return bool(re.search(r"\d", token)) and bool(re.search(r"[A-Z]", token)) and len(token) >= 5


def normalize_merchant(raw_description: str) -> str:
    text = ascii_upper(raw_description).strip()
    text = REFUND_RE.sub("", text)
    text = PREFIX_RE.sub("", text)
    text = DOMAIN_RE.sub("", text)
    text = re.sub(r"[^\w.&' -]", " ", text)  # yıldız, slash vb.
    tokens = text.split()
    if not tokens:
        return ascii_upper(raw_description).strip()

    # İlk token her zaman kalır (örn. "A101"); sondan kod / şehir / şirket eki at
    while len(tokens) > 1 and (_is_code(tokens[-1]) or tokens[-1] in TRAILING_STOP):
        tokens.pop()
    # Ortadaki kodları da at ("SPOTIFY P1A2B3 TR" gibi)
    tokens = [tokens[0]] + [t for t in tokens[1:] if not _is_code(t)]
    return " ".join(tokens).strip(" -.")


def display_name(merchant: str) -> str:
    """Rapor ve sorularda gösterim için: 'BURGER KING' → 'Burger King'."""
    return " ".join(w if len(w) <= 3 and w.isupper() and any(c.isdigit() for c in w) else w.capitalize()
                    for w in merchant.split())
