"""Ingestion agent (doc.md §9.1).

Strateji:
  0. PDF metni çıkarılır ve PII maskelenir (şablon da LLM de yalnızca maskeli metni görür).
  1. Banka tanınıyorsa şablonla deterministik parse → doğrulama.
  2. Doğrulama başarısızsa veya banka tanınmıyorsa → LLM ile çıkarma (maskelenmiş metin)
     → tekrar doğrulama. En fazla MAX_RETRIES yeniden deneme.
  3. Hâlâ tutmuyorsa ekstre "doğrulanmadı" olarak işaretlenir; fark tutarı raporlanır.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.config import get_settings
from app.models import ParsedStatement, Statement, Transaction, accounting_month
from app.tools.pdf_tools import extract_text, file_hash, validate_totals
from app.tools.pii import mask_pii
from app.tools.statement_parsers import ParseError, UnknownBankError, detect_bank

log = logging.getLogger(__name__)

MAX_RETRIES = 2

# (pdf metni, deneme no) → (ekstre, işlemler). Adım 5'te LLM ile uygulanacak.
LlmExtractor = Callable[[str, int], tuple[Statement, list[Transaction]]]


class IngestionError(Exception):
    """Ekstre hiçbir stratejiyle çıkarılamadı."""


@dataclass
class IngestionAgent:
    llm_extractor: LlmExtractor | None = None
    attempts_log: list[str] = field(default_factory=list)

    def run(self, path: Path | str) -> ParsedStatement:
        path = Path(path)
        # FR-07: metin çıkarılır çıkarılmaz maskelenir; ham metin hiçbir adıma aktarılmaz
        masked = mask_pii(extract_text(path))  # PdfReadError yukarı iletilir
        text = masked.text
        digest = file_hash(path)
        self.attempts_log = [f"PII maskelendi ({masked.summary()})"]

        best: ParsedStatement | None = None
        template = detect_bank(text)
        if template:
            try:
                st, txns = template.parse(text)
                best = self._finish(st, txns, digest, "template")
                self.attempts_log.append(f"şablon ({template.name}): {self._status(best)}")
                if best.verified:
                    return best
            except ParseError as exc:
                self.attempts_log.append(f"şablon ({template.name}) hata: {exc}")
        else:
            self.attempts_log.append("banka tanınmadı")

        if self.llm_extractor is None:
            if best is None:
                raise IngestionError(
                    "Banka formatı tanınmadı ve LLM ile çıkarma etkin değil"
                    if template is None else "Şablonla çıkarma başarısız ve LLM ile çıkarma etkin değil"
                )
            return best

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                st, txns = self.llm_extractor(text, attempt)
            except Exception as exc:  # LLM/şema hatası → bir sonraki deneme
                self.attempts_log.append(f"LLM deneme {attempt} hata: {exc}")
                continue
            candidate = self._finish(st, txns, digest, "llm")
            self.attempts_log.append(f"LLM deneme {attempt}: {self._status(candidate)}")
            if candidate.verified:
                return candidate
            if best is None or abs(candidate.validation.difference) < abs(best.validation.difference):
                best = candidate

        if best is None:
            raise IngestionError("Ekstre hiçbir stratejiyle çıkarılamadı")
        return best

    @staticmethod
    def _finish(st: Statement, txns: list[Transaction], digest: str, strategy: str) -> ParsedStatement:
        st = st.model_copy(update={"file_hash": digest})
        txns = [t.model_copy(update={"accounting_month": accounting_month(t, st)}) for t in txns]
        tolerance = get_settings().validation_tolerance
        return ParsedStatement(
            statement=st, transactions=txns,
            validation=validate_totals(st, txns, tolerance), strategy=strategy,
        )

    @staticmethod
    def _status(parsed: ParsedStatement) -> str:
        v = parsed.validation
        return "doğrulandı" if parsed.verified else f"tutmadı (fark {v.difference:+.2f} TL)"


__all__ = ["IngestionAgent", "IngestionError", "UnknownBankError", "MAX_RETRIES"]
