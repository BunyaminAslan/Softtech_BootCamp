"""Anlamsal işlem arama (RAG, doc.md §10 ve §9.5 `search_transactions`).

- Embedding: LM Studio (OpenAI uyumlu /v1/embeddings), model `EMBEDDING_MODEL`. Varsayılan çok dilli
  Qwen3-Embedding-0.6B (nomic Türkçe anlamda zayıf kaldı, TODO Q-03). Modele özgü önekler
  `EMBEDDING_PREFIXES` ile embedder içinde eklenir (Qwen3: sorguya talimat; nomic: search_document/query).
- Vektör deposu: Chroma (kalıcı, `CHROMA_PATH`), koleksiyon `transactions`, kosinüs uzaklığı.
  Chroma'nın kendi varsayılan embedding modeli kullanılmaz (indirme yok, NFR-01); vektörleri biz veririz.
- Eşitleme artımlıdır: doküman metni değişen (örn. kategori değişti) işlemler yeniden gömülür,
  DB'de olmayanlar indeksten silinir.
- Arama sonucu ham işlem kayıtlarıdır; rakamlar SQL'deki değerlerdir (LLM hesaplamaz).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.db.repository import Repository, from_cents
from app.tools.merchant import display_name
from app.tools.sql_queries import MONTH_RE

log = logging.getLogger(__name__)

COLLECTION = "transactions"
EMBED_BATCH = 64
DEFAULT_K = 8
MAX_K = 30
MAX_PER_MERCHANT = 3  # aynı işyerinin tekrarları sonuçları doldurmasın (çeşitlilik)
TYPE_WORDS = {"harcama": "harcama", "odeme": "kart borcu ödemesi", "iade": "iade", "ucret": "kart ücreti masrafı",
              "faiz": "faiz", "nakit_avans": "nakit avans", "borc_yapilandirma": "borç yapılandırma erteleme"}

# (metinler, tür: "document" | "query") → vektörler
Embedder = Callable[[list[str], str], list[list[float]]]

QWEN3_QUERY_INSTRUCT = "Instruct: Given a search query, retrieve relevant credit card transactions\nQuery: "
EMBEDDING_PREFIXES = {  # model adında geçen anahtar → (belge öneki, sorgu öneki)
    "nomic": ("search_document: ", "search_query: "),
    "qwen3": ("", QWEN3_QUERY_INSTRUCT),
}


def prefixes_for(model: str) -> tuple[str, str]:
    return next((v for k, v in EMBEDDING_PREFIXES.items() if k in model.lower()), ("", ""))


class EmbeddingUnavailableError(RuntimeError):
    """Embedding modeline ulaşılamadı."""


def lmstudio_embedder() -> Embedder:
    from openai import OpenAI

    from app.config import get_settings

    settings = get_settings()
    client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=settings.llm_timeout)

    doc_prefix, query_prefix = prefixes_for(settings.embedding_model)

    def embed(texts: list[str], kind: str = "document") -> list[list[float]]:
        prefix = query_prefix if kind == "query" else doc_prefix
        try:
            response = client.embeddings.create(model=settings.embedding_model, input=[prefix + t for t in texts])
        except Exception as exc:  # bağlantı, model yüklü değil vb.
            raise EmbeddingUnavailableError(
                f"Embedding modeli kullanılamıyor ({settings.embedding_model}): {exc.__class__.__name__}") from exc
        return [d.embedding for d in sorted(response.data, key=lambda d: d.index)]

    return embed


def _category_hint(category: str | None) -> str:
    """Kategorinin açıklama kelimeleri (örn. Seyahat → 'havayolu, otel...'); anlamsal eşleşmeyi güçlendirir."""
    from app.agents.categorizer import CATEGORY_GUIDE
    from app.models import Category

    try:
        return CATEGORY_GUIDE.get(Category(category), "") if category else ""
    except ValueError:
        return ""


def document_text(row) -> str:
    """doc.md §10: "{tarih} {merchant} {ham_aciklama} {tutar} TL {kategori}" (+ kategori açıklaması, tip, taksit)."""
    merchant = display_name(row["merchant"]) if row["merchant"] else ""
    amount = f"{from_cents(row['amount_cents']):.2f}"
    category = row["category"] or ""
    hint = _category_hint(category)
    parts = [row["txn_date"], merchant, row["raw_description"], f"{amount} TL",
             f"{category} ({hint})" if hint else category, TYPE_WORDS.get(row["txn_type"], row["txn_type"])]
    if row["installment_no"]:
        parts.append(f"taksit {row['installment_no']}/{row['installment_total']}")
    return " | ".join(p for p in parts if p)


def _metadata(row) -> dict[str, Any]:
    return {
        "txn_id": row["id"], "month": row["accounting_month"], "date": row["txn_date"], "bank": row["bank"],
        "card": row["card"], "category": row["category"] or "", "type": row["txn_type"],
        "merchant": display_name(row["merchant"]) if row["merchant"] else "",
        "description": row["raw_description"],
        "amount": float(from_cents(row["amount_cents"])),
    }


class TransactionIndex:
    def __init__(self, repo: Repository, path: Path | str | None = None, embedder: Embedder | None = None,
                 client=None, model_name: str | None = None) -> None:
        import chromadb

        from app.config import get_settings

        self.repo = repo
        self.embed = embedder or lmstudio_embedder()
        self.model_name = model_name or (get_settings().embedding_model if embedder is None else "custom")
        if client is None:
            client = chromadb.PersistentClient(path=str(path or get_settings().chroma_path),
                                               settings=chromadb.Settings(anonymized_telemetry=False))
        self.collection = client.get_or_create_collection(
            COLLECTION, embedding_function=None,
            metadata={"hnsw:space": "cosine", "embedding_model": self.model_name})
        built_with = (self.collection.metadata or {}).get("embedding_model")
        if built_with != self.model_name:
            # Farklı modelin vektörleri (boyut/uzay farklı) karıştırılamaz → koleksiyon sıfırdan kurulur
            log.info("embedding modeli değişti (%s → %s), RAG indeksi sıfırlanıyor", built_with, self.model_name)
            client.delete_collection(COLLECTION)
            self.collection = client.create_collection(
                COLLECTION, embedding_function=None,
                metadata={"hnsw:space": "cosine", "embedding_model": self.model_name})

    # ------------------------------------------------------------ eşitleme
    def sync(self) -> dict[str, int]:
        """DB ile indeksi eşitler. Döner: {eklenen, guncellenen, silinen, toplam}."""
        rows = self.repo.transactions_for_index()
        wanted = {str(r["id"]): (document_text(r), _metadata(r)) for r in rows}
        existing = self.collection.get(include=["documents"])
        current = dict(zip(existing["ids"], existing["documents"]))

        stale = [i for i in current if i not in wanted]
        if stale:
            self.collection.delete(ids=stale)
        todo = [i for i, (doc, _) in wanted.items() if current.get(i) != doc]
        for start in range(0, len(todo), EMBED_BATCH):
            ids = todo[start:start + EMBED_BATCH]
            docs = [wanted[i][0] for i in ids]
            vectors = self.embed(docs, "document")
            self.collection.upsert(ids=ids, documents=docs, embeddings=vectors, metadatas=[wanted[i][1] for i in ids])
        added = sum(1 for i in todo if i not in current)
        stats = {"eklenen": added, "guncellenen": len(todo) - added, "silinen": len(stale), "toplam": len(wanted)}
        log.info("RAG indeks eşitlendi: %s", stats)
        return stats

    # ------------------------------------------------------------ arama
    def search(self, query: str, k: int = DEFAULT_K, month: str | list[str] | None = None, card: str | None = None,
               category: str | None = None, txn_type: str | None = None,
               max_per_merchant: int | None = MAX_PER_MERCHANT, include_payments: bool = False) -> dict:
        """Anlamsal işlem arama. Filtreler: month ('YYYY-MM'), card (son 4), category, txn_type.

        Kart borcu ödemeleri ('odeme') harcama değildir; txn_type verilmedikçe ve include_payments=False iken
        sonuçlara girmez.

        `max_per_merchant`: aynı işyerinden en fazla kaç sonuç (None → sınırsız, tüm tekrarlar).
        """
        if not query or not query.strip():
            return {"ok": False, "error": "query boş olamaz"}
        if not isinstance(k, int) or not 1 <= k <= MAX_K:
            return {"ok": False, "error": f"k 1-{MAX_K} arası olmalı"}
        if month is not None and not all(MONTH_RE.match(m) for m in ([month] if isinstance(month, str) else month)):
            return {"ok": False, "error": "month 'YYYY-MM' biçiminde olmalı"}
        where = self._where(month, card, category, txn_type, include_payments)

        total = self.collection.count()
        if total == 0:
            return {"ok": True, "data": {"query": query, "results": [], "note": "İndeks boş: henüz ekstre yok."}}
        vector = self.embed([query.strip()], "query")[0]
        fetch = min(total, k if max_per_merchant is None else k * 5)
        found = self.collection.query(query_embeddings=[vector], n_results=fetch, where=where,
                                      include=["metadatas", "documents", "distances"])
        results, per_merchant = [], {}
        for meta, doc, dist in zip(found["metadatas"][0], found["documents"][0], found["distances"][0]):
            key = meta.get("merchant") or meta.get("description")
            if max_per_merchant is not None and per_merchant.get(key, 0) >= max_per_merchant:
                continue
            per_merchant[key] = per_merchant.get(key, 0) + 1
            results.append(_hit(meta, doc, round(1 - dist, 3)))
            if len(results) == k:
                break
        return {"ok": True, "data": {"query": query, "filters": _filter_summary(month, card, category, txn_type),
                                     "results": results}}

    @staticmethod
    def _where(month: str | list[str] | None, card: str | None, category: str | None, txn_type: str | None,
               include_payments: bool) -> dict | None:
        """month: tek ay veya ay listesi (boş liste/None → tüm aylar)."""
        if isinstance(month, list):
            month = month[0] if len(month) == 1 else ({"$in": month} if month else None)
        filters: list[dict] = [{key: value} for key, value in
                               (("month", month), ("card", card), ("category", category), ("type", txn_type)) if value]
        if not txn_type and not include_payments:
            filters.append({"type": {"$ne": "odeme"}})
        return None if not filters else filters[0] if len(filters) == 1 else {"$and": filters}

    def name_matches(self, names: list[str], month: str | list[str] | None = None, card: str | None = None,
                     category: str | None = None, include_payments: bool = False, limit: int = MAX_K) -> dict:
        """Hibrit getirmenin metin ayağı: işyeri adı / ekstre açıklamasında `names`'ten biri geçen işlemler
        (Türkçe harf ve büyük/küçük harf duyarsız). Embedding'in özel isimlerde zayıf kaldığı durumlar için."""
        wanted = [tr_fold(n).replace(" ", "") for n in names if n and n.strip()]
        if not wanted or self.collection.count() == 0:
            return {"ok": True, "data": {"results": []}}
        found = self.collection.get(where=self._where(month, card, category, None, include_payments),
                                    include=["metadatas", "documents"])
        results = []
        for meta, doc in zip(found["metadatas"], found["documents"]):
            text = tr_fold(f"{meta.get('merchant', '')} {meta.get('description', '')}").replace(" ", "")
            if any(w in text for w in wanted):
                results.append(_hit(meta, doc, None))
        results.sort(key=lambda h: h["date"])
        return {"ok": True, "data": {"results": results[:limit]}}


_TR_FOLD = str.maketrans("ıİçÇğĞöÖşŞüÜ", "iicCgGoOsSuU")


def tr_fold(text: str) -> str:
    """Türkçe harfleri sadeleştirip küçük harfe çevirir: 'BİTAKSİ' → 'bitaksi'."""
    return text.translate(_TR_FOLD).lower()


def _hit(meta: dict, doc: str, score: float | None) -> dict:
    return {**meta, "id": meta["txn_id"], "text": doc, "score": score}


def _filter_summary(month, card, category, txn_type) -> dict:
    return {k: v for k, v in (("month", month), ("card", card), ("category", category), ("type", txn_type)) if v}


def sync_index(repo: Repository, embedder: Embedder | None = None) -> dict[str, int] | str:
    """CLI için: eşitler; embedding yoksa uyarı metni döner (yükleme yine başarılı sayılır)."""
    try:
        return TransactionIndex(repo, embedder=embedder).sync()
    except EmbeddingUnavailableError as exc:
        return f"RAG indeksi güncellenemedi: {exc}. Embedding modeli açılınca `finans indeks` çalıştırın."

