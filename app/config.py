"""Uygulama ayarları: `.env` dosyasından okunur."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    llm_base_url: str
    llm_api_key: str
    llm_timeout: float
    agent_model: str
    embedding_model: str
    db_path: Path
    chroma_path: Path
    reports_dir: Path
    category_confidence_threshold: float
    validation_tolerance: Decimal
    anomaly_new_merchant_threshold: Decimal
    typewriter_effect: bool = True
    show_agent_steps: bool = True


def _path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else PROJECT_ROOT / path


def _flag(name: str, default: str = "true") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "false", "hayir", "hayır", "no")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv(PROJECT_ROOT / ".env")
    return Settings(
        llm_base_url=os.getenv("LLM_BASE_URL", "http://localhost:1234/v1"),
        llm_api_key=os.getenv("LLM_API_KEY", "lm-studio"),
        llm_timeout=float(os.getenv("LLM_TIMEOUT", "180")),
        agent_model=os.getenv("AGENT_MODEL", "qwen3-14b"),
        embedding_model=os.getenv("EMBEDDING_MODEL", "text-embedding-qwen3-embedding-0.6b"),
        db_path=_path(os.getenv("DB_PATH", "data/finans.db")),
        chroma_path=_path(os.getenv("CHROMA_PATH", "data/chroma")),
        reports_dir=_path(os.getenv("REPORTS_DIR", "reports")),
        category_confidence_threshold=float(os.getenv("CATEGORY_CONFIDENCE_THRESHOLD", "0.75")),
        validation_tolerance=Decimal(os.getenv("VALIDATION_TOLERANCE", "0.01")),
        anomaly_new_merchant_threshold=Decimal(os.getenv("ANOMALY_NEW_MERCHANT_THRESHOLD", "5000")),
        typewriter_effect=_flag("TYPEWRITER_EFFECT"),
        show_agent_steps=_flag("SHOW_AGENT_STEPS"),
    )
