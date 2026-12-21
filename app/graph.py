"""LangGraph akışları.

İşleme akışı (`finans yukle`, doc.md §8.2):

    ingest ──► categorize ──► (soru var mı?) ──► ask_user [interrupt] ──► save
                                   └───────────────── hayır ─────────────────┘

`ask_user` düğümü LangGraph `interrupt` ile durur; CLI soruları kullanıcıya gösterir ve
`Command(resume=cevaplar)` ile akışı devam ettirir.
"""

from __future__ import annotations

import logging
from operator import add
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.agents.categorizer import CategorizerAgent
from app.agents.ingestion import IngestionAgent, IngestionError
from app.db.repository import DuplicateStatementError, Repository
from app.models import ParsedStatement
from app.tools.pdf_tools import PdfReadError

log = logging.getLogger(__name__)

# Checkpoint'e yazılan kendi tiplerimiz (msgpack izin listesi; bilinmeyen tipler reddedilir)
CHECKPOINT_TYPES = [
    ("app.models", name)
    for name in ("ParsedStatement", "Statement", "Transaction", "ValidationResult",
                 "TxnType", "Category", "CategorySource")
]


def _checkpointer() -> InMemorySaver:
    return InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES))


class FileResult(TypedDict, total=False):
    file: str
    status: str  # ok | unverified | duplicate | error
    message: str
    bank: str
    card: str
    period: str
    txn_count: int
    notes: list[str]


class IngestState(TypedDict, total=False):
    paths: list[str]
    parsed: list[ParsedStatement]
    files: list[str]  # parsed ile aynı sırada dosya adları
    results: Annotated[list[FileResult], add]
    questions: list[dict]
    answers: dict[str, str | None]
    stats: dict[str, int]


def resume_with(answers: dict[str, str | None]) -> Command:
    """Kullanıcı cevaplarıyla akışı sürdürür. Cevaplar sarmalanır: LangGraph boş `{}` resume değerini
    "cevap yok" sayıp aynı soruyu tekrar sorar (sonsuz döngü) — sarmalı sözlük hiçbir zaman boş değildir."""
    return Command(resume={"answers": answers})


def build_ingest_graph(repo: Repository, ingestion: IngestionAgent, categorizer: CategorizerAgent):
    def ingest(state: IngestState) -> dict[str, Any]:
        parsed_list, files, results = [], [], []
        seen_hashes: set[str] = set()
        for raw_path in state["paths"]:
            path = Path(raw_path)
            try:
                parsed = ingestion.run(path)
            except (PdfReadError, IngestionError) as exc:
                results.append(FileResult(file=path.name, status="error", message=str(exc)))
                continue
            st = parsed.statement
            info = dict(file=path.name, bank=st.bank, card=st.card_last4,
                        period=f"{st.period_start:%d.%m.%Y} - {st.period_end:%d.%m.%Y}",
                        txn_count=len(parsed.transactions), notes=list(ingestion.attempts_log))
            if repo.find_duplicate(parsed) is not None or st.file_hash in seen_hashes:  # FR-06
                results.append(FileResult(**info, status="duplicate"))
                continue
            seen_hashes.add(st.file_hash)
            parsed_list.append(parsed)
            files.append(path.name)
        return {"parsed": parsed_list, "files": files, "results": results}

    def categorize(state: IngestState) -> dict[str, Any]:
        if not state["parsed"]:
            return {"questions": []}
        result = categorizer.run(state["parsed"])
        return {"parsed": result.statements, "questions": [q.to_dict() for q in result.questions],
                "stats": result.stats}

    def ask_user(state: IngestState) -> dict[str, Any]:
        answers = interrupt({"questions": state["questions"]})["answers"]
        parsed = categorizer.apply_answers(state["parsed"], answers)
        return {"parsed": parsed, "answers": answers}

    def save(state: IngestState) -> dict[str, Any]:
        results = []
        for parsed, file in zip(state.get("parsed", []), state.get("files", [])):
            st = parsed.statement
            info = dict(file=file, bank=st.bank, card=st.card_last4,
                        period=f"{st.period_start:%d.%m.%Y} - {st.period_end:%d.%m.%Y}",
                        txn_count=len(parsed.transactions))
            try:
                repo.save_statement(parsed)
            except DuplicateStatementError:
                results.append(FileResult(**info, status="duplicate"))
                continue
            if parsed.verified:
                results.append(FileResult(**info, status="ok"))
            else:
                diff = parsed.validation.difference if parsed.validation else None
                results.append(FileResult(**info, status="unverified",
                                          message=f"fark {diff:+.2f} TL" if diff is not None else ""))
        return {"results": results}

    def route_after_categorize(state: IngestState) -> str:
        return "ask_user" if state.get("questions") else "save"

    graph = StateGraph(IngestState)
    graph.add_node("ingest", ingest)
    graph.add_node("categorize", categorize)
    graph.add_node("ask_user", ask_user)
    graph.add_node("save", save)
    graph.add_edge(START, "ingest")
    graph.add_edge("ingest", "categorize")
    graph.add_conditional_edges("categorize", route_after_categorize, ["ask_user", "save"])
    graph.add_edge("ask_user", "save")
    graph.add_edge("save", END)
    return graph.compile(checkpointer=_checkpointer())
