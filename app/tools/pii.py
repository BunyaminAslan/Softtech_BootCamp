"""PII maskeleme (FR-07).

Ekstre metni LLM'e ve sonraki adımlara gitmeden önce maskelenir:
- Kart numarası  → `**** **** **** 1234` (yalnızca son 4 hane kalır)
- IBAN           → `[IBAN]`
- TCKN           → `[TCKN]` (checksum doğrulamalı; rastgele 11 haneli sayılar maskelenmez)
- Telefon        → `[TELEFON]`
- Ad-soyad       → `[AD SOYAD]` (etiketten bulunur, metnin her yerinde değiştirilir)
- Adres          → `[ADRES]` (etiketli veya adres anahtar kelimeli satırlar)

Maskelenen değerlerin kendisi hiçbir yerde saklanmaz/loglanmaz; yalnızca adetleri raporlanır.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

CARD_MASK = "**** **** **** "
IBAN_TOKEN = "[IBAN]"
TCKN_TOKEN = "[TCKN]"
PHONE_TOKEN = "[TELEFON]"
NAME_TOKEN = "[AD SOYAD]"
ADDRESS_TOKEN = "[ADRES]"

_UP = "A-ZÇĞİÖŞÜ"
_LOW = "a-zçğıöşü"

IBAN_RE = re.compile(r"\bTR(?:\s?\d){24}\b", re.IGNORECASE)
CARD_RE = re.compile(r"(?<![\d*])(?:\d{4}[ -]?){3}(\d{4})(?!\d)")
TCKN_RE = re.compile(r"(?<![\d.,])([1-9]\d{10})(?![\d.,])")
PHONE_RE = re.compile(
    r"(?<![\d.,])(?:\+90[\s-]?|0)[2-5]\d{2}[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?![\d.,])"
)
NAME_LABEL_RE = re.compile(
    rf"(?i:Kart Sahibi|Kart Hamili|Hesap Sahibi|Ad Soyad|Ad-Soyad|Adı Soyadı|Müşteri|Sayın|Alıcı)\s*:?\s*"
    rf"((?:[{_UP}][{_UP}{_LOW}]+[ \t]*){{2,4}})"
)
# Ad yerine geçmeyen kelimeler (ASCII büyük harfle karşılaştırılır): "Müşteri Hizmetleri" ad değildir.
NAME_STOP_WORDS = {"TCKN", "TC", "T.C.", "TEL", "TELEFON", "KART", "NO", "ADRES", "MUSTERI", "NUMARASI",
                   "HIZMETLERI", "ILETISIM", "MERKEZI", "TEMSILCISI", "HATTI", "LIMITI", "LIMIT"}
# "Müşteri No 12345678 AD SOYAD" ve "**** **** **** 1234 AD SOYAD Harcamaları" kalıpları
NAME_AFTER_NUMBER_RE = re.compile(
    rf"(?i:Müşteri No|Müşteri Numarası)\s*:?\s*\d+[ \t]+((?:[{_UP}][{_UP}]+[ \t]*){{2,4}})"
)
NAME_AFTER_CARD_RE = re.compile(
    rf"\*{{4}}[ \t]\d{{4}}[ \t]+((?:[{_UP}][{_UP}]+[ \t]+){{2,4}})(?=Harcama|Ek Kart|Asıl Kart)"
)
ADDRESS_LABEL_RE = re.compile(r"(Adres\s*:\s*)(.+?)(?=\s+Tel\b|$)", re.MULTILINE)
# Satır içine karışmış adres parçası: blok/kat/daire işaretinden satır sonuna kadar,
# veya satır sonunda "posta kodu + İLÇE İL".
ADDRESS_FRAGMENT_RE = re.compile(
    rf"(?:\b(?:BLK|BLOK|KAT|DAİRE|DAIRE)\s*:\s*\S+|\b\d+\.\s?KAT\b|\bSİT\.|\bSİTESİ\b|\bD\s*:\s*\d+).*$"
    rf"|\b0?\d{{5}}[ \t]+[{_UP}]{{3,}}(?:[ \t]+[{_UP}]{{3,}})?[ \t]*$",
    re.MULTILINE,
)
TXN_LINE_RE = re.compile(
    r"^\s*(?:\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?|\d{1,2} (?:Ocak|Şubat|Mart|Nisan|Mayıs|Haziran|Temmuz|Ağustos|"
    r"Eylül|Ekim|Kasım|Aralık) \d{4})\b"
)
ADDRESS_HINT_RE = re.compile(
    r"\b(?:Mah\.|Mahallesi|Cad\.|Caddesi|Sok\.|Sokak|Sokağı|Bulvarı|Blv\.|Apt\.|Apartmanı)",
    re.IGNORECASE,
)
# Tutar içeren satırlar işlem satırıdır; adres sezgiseli bunlara uygulanmaz
AMOUNT_RE = re.compile(r"\d,\d{2}\b|\d\.\d{2}\b")


@dataclass
class MaskResult:
    text: str
    counts: Counter = field(default_factory=Counter)

    def summary(self) -> str:
        if not self.counts:
            return "PII bulunamadı"
        return ", ".join(f"{k}: {v}" for k, v in sorted(self.counts.items()))


def is_valid_tckn(value: str) -> bool:
    """TCKN algoritması: 11 hane, ilk hane 0 değil, 10. ve 11. hane kontrol haneleri."""
    if len(value) != 11 or not value.isdigit() or value[0] == "0":
        return False
    d = [int(c) for c in value]
    d10 = ((d[0] + d[2] + d[4] + d[6] + d[8]) * 7 - (d[1] + d[3] + d[5] + d[7])) % 10
    d11 = sum(d[:10]) % 10
    return d[9] == d10 and d[10] == d11


def _fold(word: str) -> str:
    return word.translate(str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")).upper()


def _clean_name(raw: str) -> str | None:
    words = []
    for word in raw.split():
        if _fold(word.rstrip(":")) in NAME_STOP_WORDS or word.endswith(":"):
            break
        words.append(word)
    return " ".join(words) if len(words) >= 2 else None


def mask_pii(text: str) -> MaskResult:
    counts: Counter = Counter()

    def sub(pattern: re.Pattern, repl, s: str, key: str) -> str:
        new, n = pattern.subn(repl, s)
        counts[key] += n
        return new

    # Sıra önemli: IBAN içindeki rakamlar kart/TCKN gibi görünmesin
    text = sub(IBAN_RE, IBAN_TOKEN, text, "iban")
    text = sub(CARD_RE, lambda m: CARD_MASK + m.group(1), text, "kart")
    text = sub(PHONE_RE, PHONE_TOKEN, text, "telefon")

    def tckn_repl(m: re.Match) -> str:
        if is_valid_tckn(m.group(1)):
            counts["tckn"] += 1
            return TCKN_TOKEN
        return m.group(0)

    text = TCKN_RE.sub(tckn_repl, text)

    # Ad-soyad: etiketten bul, metnin her yerinde değiştir
    names = {n for pattern in (NAME_LABEL_RE, NAME_AFTER_NUMBER_RE, NAME_AFTER_CARD_RE)
             for m in pattern.finditer(text) if (n := _clean_name(m.group(1)))}
    for name in sorted(names, key=len, reverse=True):
        # kelimeler arası boşluk sayısı farklı olabilir ("AD  SOYAD")
        pattern = re.compile(r"\s+".join(re.escape(w) for w in name.split()), re.IGNORECASE)
        text = sub(pattern, NAME_TOKEN, text, "ad_soyad")

    # Adres: etiketli
    text = sub(ADDRESS_LABEL_RE, lambda m: m.group(1) + ADDRESS_TOKEN, text, "adres")

    # Adres: etiketsiz ama adres anahtar kelimesi içeren, tutar içermeyen satırlar
    lines = []
    for line in text.splitlines():
        if ADDRESS_TOKEN not in line and ADDRESS_HINT_RE.search(line) and not AMOUNT_RE.search(line):
            tel = re.search(r"\s+Tel\b", line)
            line = ADDRESS_TOKEN + (line[tel.start():] if tel else "")
            counts["adres"] += 1
        lines.append(line)
    text = "\n".join(lines)

    # Adres: başka satıra karışmış parçalar (blok/kat/daire, posta kodu + ilçe/il) — tam satır kuralından sonra.
    # Tarihle başlayan satırlar işlem satırıdır ("BİLET SİTESİ 1.396,00" gibi) ve atlanır.
    lines = []
    for line in text.splitlines():
        if not TXN_LINE_RE.match(line):
            line = sub(ADDRESS_FRAGMENT_RE, ADDRESS_TOKEN, line, "adres")
        lines.append(line)
    text = "\n".join(lines)

    return MaskResult(text=text, counts=+counts)
