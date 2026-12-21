"""PDF okuma, banka tespiti ve ekstre doğrulama araçları (Ingestion agent'ın araçları)."""

from __future__ import annotations

import hashlib
import re
from decimal import Decimal
from pathlib import Path

import pdfplumber
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException

from app.models import Statement, Transaction, ValidationResult


class PdfReadError(Exception):
    """PDF okunamadı (şifreli, bozuk veya taranmış görsel)."""


# ---------------------------------------------------------------- EBCDIC fontlu PDF'ler
# Bazı bankaların PDF'lerinde (örn. Akbank/Axess) font, harfleri EBCDIC (Türkçe, cp1026)
# kodlarıyla çiziyor ve Unicode eşlemesi içermiyor. pdfminer bu kodların bir kısmını
# StandardEncoding'e göre yanlış harfe çeviriyor, kalanını "(cid:N)" olarak bırakıyor.
# Her ikisi de ham bayta geri çevrilip cp1026 ile çözülür.
CID_RE = re.compile(r"\(cid:(\d+)\)")
GARBLED_MIN_CIDS = 50
GARBLED_MIN_RATIO = 0.05  # (cid:N) parçalarının metne oranı

# Fontun Türkçe harfler için cp1026'dan saptığı yerler (gözlemlenen; çözme sonrası uygulanır).
# Belirsiz olanlar (aynı kod hem 'y' hem 'ı' olabiliyor: x, y, z, w, v) bilerek eşlenmez.
EBCDIC_TR_FIXES = {
    "]": "İ", "×": "İ", "#": "Ö", '"': "Ü", "¢": "Ş", "[": "Ç", "\xad": "Ğ",
    "$": "ş", "¡": "ş", "ç": "ş", "\\": "ü", "~": "ö", "{": "ç", "¿": "ı", "ÃÑ": "ı",
}


def _standard_encoding_reverse() -> dict[str, int]:
    from pdfminer.glyphlist import glyphname2unicode
    from pdfminer.latin_enc import ENCODING

    rev: dict[str, int] = {}
    for name, std, _mac, _win, _pdf in ENCODING:
        if std is not None and name in glyphname2unicode:
            rev.setdefault(glyphname2unicode[name], std)
    return rev


def is_garbled(text: str) -> bool:
    cids = len(CID_RE.findall(text))
    return cids >= GARBLED_MIN_CIDS and cids * 8 / max(len(text), 1) >= GARBLED_MIN_RATIO


def decode_ebcdic(text: str) -> str:
    """'(cid:N)' + StandardEncoding karışık metni ham baytlara çevirip cp1026 (Türkçe EBCDIC) ile çözer."""
    rev = _standard_encoding_reverse()
    out = []
    for line in text.splitlines():
        raw = bytearray()
        for m in re.finditer(r"\(cid:(\d+)\)|(.)", line):
            if m.group(1):
                raw.append(int(m.group(1)) & 0xFF)
            elif m.group(2) == " ":
                raw.append(0x40)  # EBCDIC boşluk
            else:
                raw.append(rev.get(m.group(2), 0x6F))  # bilinmeyen → '?'
        decoded = raw.decode("cp1026")
        for wrong, right in EBCDIC_TR_FIXES.items():
            decoded = decoded.replace(wrong, right)
        out.append(decoded)
    return "\n".join(out)


def file_hash(path: Path | str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def extract_text(path: Path | str) -> str:
    """PDF'in tüm sayfalarındaki metni döner. Okunamazsa PdfReadError fırlatır."""
    path = Path(path)
    if not path.exists():
        raise PdfReadError(f"Dosya bulunamadı: {path}")
    try:
        with pdfplumber.open(path) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    except (PDFPasswordIncorrect, PdfminerException) as exc:
        cause = exc.__cause__ or exc
        if isinstance(cause, PDFPasswordIncorrect) or "password" in str(exc).lower():
            raise PdfReadError(f"PDF şifreli: {path.name}") from exc
        raise PdfReadError(f"PDF bozuk veya okunamıyor: {path.name}") from exc
    except Exception as exc:  # pdfminer bozuk dosyada farklı hatalar fırlatabilir
        raise PdfReadError(f"PDF bozuk veya okunamıyor: {path.name} ({exc.__class__.__name__})") from exc
    if not text.strip():
        raise PdfReadError(f"PDF'te metin yok (taranmış görsel olabilir): {path.name}")
    if is_garbled(text):
        text = decode_ebcdic(text)
    return text


def validate_totals(
    statement: Statement, transactions: list[Transaction], tolerance: Decimal = Decimal("0.01")
) -> ValidationResult:
    """K-01: önceki borç − ödemeler − iadeler + harcamalar + ücretler/faiz/avans = dönem borcu.

    Tutarlar işaretli tutulduğundan formül: önceki borç + Σ tutar.
    """
    computed = statement.previous_balance + sum((t.amount for t in transactions), Decimal("0"))
    return ValidationResult(
        ok=abs(computed - statement.total_debt) <= tolerance,
        expected_total=statement.total_debt,
        computed_total=computed,
    )
