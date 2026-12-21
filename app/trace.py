"""Agent adımlarının canlı izi ("düşünce akışı").

Agent'lar yaptıklarını kısa Türkçe cümlelerle buraya bildirir (`emit`): sınıflandırma gerekçesi, arama planı,
çağrılan araçlar, rakam doğrulaması, yeniden deneme... CLI bu akışı dinler (`listening`) ve satırları geldikleri
anda soluk renkte basar. Dinleyen yoksa `emit` hiçbir şey yapmaz (testler, değerlendirme).

Araç çağrıları LangChain callback'i (`ToolTrace`) ile yakalanır; Supervisor'ın içinden çağrılan Analist'in
araçları da callback'ler alt çalıştırmalara aktarıldığı için otomatik görünür.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

Listener = Callable[[str, str], None]  # (kaynak agent, metin)
_listeners: list[Listener] = []

SUPERVISOR, ANALYST, SEARCH, ADVISOR = "Supervisor", "Analist", "Arama", "Danışman"

# Supervisor araçları; diğer tüm araçlar Analist'in SQL araçlarıdır
TOOL_LINES = {
    "ask_analyst": (SUPERVISOR, "Analist agent'ına soruyorum: {question}"),
    "search_transactions": (SUPERVISOR, "Arama agent'ına soruyorum: {question}"),
    "list_reports": (SUPERVISOR, "Oluşturulmuş rapor dosyalarına bakıyorum"),
}


def emit(source: str, text: str) -> None:
    for listener in list(_listeners):
        listener(source, text)


@contextmanager
def listening(listener: Listener) -> Iterator[None]:
    _listeners.append(listener)
    try:
        yield
    finally:
        _listeners.remove(listener)


def _args(inputs: dict[str, Any] | None, input_str: str) -> dict[str, Any]:
    if inputs:
        return dict(inputs)
    try:
        value = json.loads(input_str)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


class ToolTrace(BaseCallbackHandler):
    """Araç çağrılarını ve hata dönen araç çıktılarını iz akışına yazar."""

    def on_tool_start(self, serialized: dict[str, Any], input_str: str, *, inputs: dict[str, Any] | None = None,
                      **kwargs: Any) -> None:
        if not _listeners:
            return
        name = (serialized or {}).get("name") or kwargs.get("name") or "araç"
        args = _args(inputs, input_str)
        if name in TOOL_LINES:
            source, template = TOOL_LINES[name]
            emit(source, template.format(question=args.get("question", "")))
        else:
            shown = ", ".join(f"{k}={v}" for k, v in args.items() if v not in (None, "", [])) or "parametresiz"
            emit(ANALYST, f"{name} aracını çağırıyorum ({shown})")

    def on_tool_end(self, output: Any, **kwargs: Any) -> None:
        if not _listeners:
            return
        text = getattr(output, "content", output)
        try:
            data = json.loads(text) if isinstance(text, str) else None
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("ok") is False:
            emit(ANALYST, f"araç hata döndü: {data.get('error', '')}")
