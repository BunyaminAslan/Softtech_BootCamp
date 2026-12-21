"""Rakam biçimlendirme ve LLM çıktısı rakam doğrulaması (doc §9.4 post-check, §12.2).

LLM rakam üretmez (BR-07): ürettiği metindeki her rakam, ona verilen girdi verisinde bulunmalıdır.
`find_unverified_numbers(text, source)` metinde geçen ama kaynakta olmayan rakamları döner.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

# Kaynak veriden bağımsız her zaman izin verilen küçük sayılar (sayımlar, "12 ay" gibi)
ALWAYS_ALLOWED = {Decimal(i) for i in range(0, 13)}

# Tarihler sayılardan önce ayıklanır ve kaynaktaki tarihlerle ayrıca karşılaştırılır.
ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})(?:-(\d{2}))?\b")  # 2026-11-08 | 2026-11
TR_DATE_RE = re.compile(r"(?<![\d.,])(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?(?![\d,]|\.\d)")  # 08.11.2026 | 08.11

# 1.234,56 | 1.234 | 1234,56 | 1234.56 | 1234 | %12,5
NUMBER_RE = re.compile(r"(?<![\w.,])-?\d{1,3}(?:\.\d{3})+(?:,\d+)?|(?<![\w.,])-?\d+(?:[.,]\d+)?")


def fmt_tl(value: float | Decimal | None) -> str:
    """1250.5 → '1.250,50 TL'."""
    if value is None:
        return "-"
    s = f"{abs(float(value)):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"-{s} TL" if float(value) < 0 else f"{s} TL"


def fmt_pct(value: float | None) -> str:
    if value is None:
        return "-"
    s = f"{abs(value):.1f}".replace(".", ",")
    return f"%{'-' if value < 0 else ''}{s}"


def parse_number(token: str) -> Decimal | None:
    """Türkçe veya noktalı biçimdeki sayıyı Decimal'e çevirir."""
    t = token.strip()
    try:
        if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+(?:,\d+)?", t):  # 1.234,56 veya 1.234
            return Decimal(t.replace(".", "").replace(",", "."))
        return Decimal(t.replace(",", "."))
    except InvalidOperation:
        return None


def extract_dates(text: str) -> tuple[list[tuple[str, tuple]], str]:
    """Metindeki tarihleri (yıl, ay, gün|None) olarak döner; tarihleri boşlukla değiştirilmiş metni de verir."""
    dates: list[tuple[str, tuple]] = []

    def iso(m: re.Match) -> str:
        dates.append((m.group(0), (int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else None)))
        return " "

    def tr(m: re.Match) -> str:
        day, month = int(m.group(1)), int(m.group(2))
        if not (1 <= day <= 31 and 1 <= month <= 12):
            return m.group(0)
        if m.group(3) is None and len(m.group(2)) != 2:  # "3.5" gibi ondalıklar tarih değildir
            return m.group(0)
        dates.append((m.group(0), (int(m.group(3)) if m.group(3) else None, month, day)))
        return " "

    text = ISO_DATE_RE.sub(iso, text)
    text = TR_DATE_RE.sub(tr, text)
    return dates, text


def _date_ok(d: tuple, allowed: set[tuple]) -> bool:
    year, month, day = d
    for y, m, dd in allowed:
        if m == month and (year is None or y == year) and (day is None or dd == day):
            return True
    return False


def extract_numbers(text: str) -> list[tuple[str, Decimal]]:
    result = []
    for m in NUMBER_RE.finditer(text):
        value = parse_number(m.group(0))
        if value is not None:
            result.append((m.group(0), value))
    return result


def collect_numbers(data: Any) -> set[Decimal]:
    """JSON benzeri yapıdaki tüm sayılar (string içindekiler dahil) ve mutlak değerleri."""
    found: set[Decimal] = set()

    def walk(x: Any) -> None:
        if isinstance(x, bool) or x is None:
            return
        if isinstance(x, (int, float, Decimal)):
            found.add(Decimal(str(x)))
        elif isinstance(x, str):
            _, rest = extract_dates(x)
            found.update(v for _, v in extract_numbers(rest))
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, (list, tuple, set)):
            for v in x:
                walk(v)

    walk(data)
    return found | {abs(v) for v in found}


def _matches(value: Decimal, allowed: set[Decimal]) -> bool:
    value = abs(value)
    if value in ALWAYS_ALLOWED:
        return True
    # Katı eşleşme: yalnızca kuruş toleransı (7850.00 = 7.850). Yuvarlanmış değer (2.759,88 → 2.760) kabul edilmez.
    return any(abs(a - value) <= Decimal("0.01") for a in allowed)


TR_MONTH_NAMES = ["ocak", "şubat", "mart", "nisan", "mayıs", "haziran", "temmuz", "ağustos", "eylül", "ekim",
                  "kasım", "aralık"]
_MONTH_ALT = "|".join(TR_MONTH_NAMES)
TR_MONTH_YEAR_RE = re.compile(rf"\b(?:({_MONTH_ALT})\w*\s+(\d{{4}})|(\d{{4}})\s+({_MONTH_ALT})\w*)", re.IGNORECASE)


def month_year_mentions(text: str) -> set[tuple]:
    """Kaynak metindeki yazıyla ay+yıl ifadeleri: "2025 Mart ayında", "Kasım 2026" → (2025, 3, None)."""
    found = set()
    for m in TR_MONTH_YEAR_RE.finditer(text):
        name, year = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        found.add((int(year), TR_MONTH_NAMES.index(name.replace("I", "ı").lower()) + 1, None))
    return found


def collect_dates(data: Any) -> set[tuple]:
    found: set[tuple] = set()

    def walk(x: Any) -> None:
        if isinstance(x, str):
            found.update(d for _, d in extract_dates(x)[0])
            found.update(month_year_mentions(x))
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, (list, tuple, set)):
            for v in x:
                walk(v)

    walk(data)
    return found


def find_unverified_numbers(text: str, source: Any) -> list[str]:
    """Metinde geçen ama kaynakta olmayan rakam ve tarihler (metindeki sırayla)."""
    dates, rest = extract_dates(text)
    allowed_dates = collect_dates(source)
    bad = [token for token, d in dates if not _date_ok(d, allowed_dates)]
    allowed = collect_numbers(source)
    # Kaynaktaki tarihlerin parçaları (yıl/ay/gün) tek başına da yazılabilir: "Kasım 2026"
    allowed |= {Decimal(part) for d in allowed_dates for part in d if part is not None}
    return bad + [token for token, value in extract_numbers(rest) if not _matches(value, allowed)]
