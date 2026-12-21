"""Yerel LLM erişimi (LM Studio, OpenAI uyumlu API). Tüm agent'lar modeli buradan alır."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from functools import lru_cache

from langchain_openai import ChatOpenAI

from app.config import get_settings


class LLMUnavailableError(Exception):
    """Yerel LLM sunucusuna bağlanılamadı (doc §12.3: 'Ollama kapalı' senaryosu)."""


def check_llm(timeout: float = 3) -> None:
    """Sunucu açık ve model yüklü mü? Değilse anlaşılır bir hata fırlatır."""
    s = get_settings()
    try:
        with urllib.request.urlopen(f"{s.llm_base_url}/models", timeout=timeout) as resp:
            models = [m["id"] for m in json.loads(resp.read()).get("data", [])]
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise LLMUnavailableError(
            f"Yerel LLM sunucusuna bağlanılamadı ({s.llm_base_url}). LM Studio açık mı?"
        ) from exc
    if s.agent_model not in models:
        raise LLMUnavailableError(
            f"Model '{s.agent_model}' sunucuda yok. Mevcut: {', '.join(models) or '-'}"
        )


def is_llm_available() -> bool:
    try:
        check_llm()
        return True
    except LLMUnavailableError:
        return False


@lru_cache(maxsize=4)
def get_chat_model(max_tokens: int | None = None) -> ChatOpenAI:
    s = get_settings()
    return ChatOpenAI(
        base_url=s.llm_base_url,
        api_key=s.llm_api_key,
        model=s.agent_model,
        temperature=0,  # NFR-04
        timeout=s.llm_timeout,
        max_retries=1,
        max_tokens=max_tokens,
    )
