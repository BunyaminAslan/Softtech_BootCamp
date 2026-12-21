"""Supervisor agent'ı — soru-cevap modu (doc.md §9.5, FR-25–28).

Akış (her soru):
1. Sınıflandırma (FR-25): `sayisal` | `anlamsal` | `karma` | `rapor` | `kapsam_disi`. Son mesajlar da verilir
   ki "peki bir önceki ay?" gibi takip soruları doğru sınıflansın.
2. `kapsam_disi` → LLM çağrılmadan kibar ret.
3. Diğerleri → Supervisor (`create_agent`, eğitimdeki Hafta 5 "agents as tools" deseni) iki araçla:
   - `ask_analyst(question)`: sayısal sorular, Analist agent'ı (SQL analiz araçları)
   - `search_transactions(question)`: arama agent'ı (app/agents/searcher.py — plan → hibrit getirme →
     LLM ile değerlendirme/re-rank → gerekirse düzeltilmiş yeniden arama)
   - `list_reports()`: oluşturulmuş aylık rapor dosyaları (reports/YYYY-MM.html|md), en yeni önce
   Sınıflandırma, soruyla birlikte ipucu olarak verilir.
4. Post-check (BR-07): son cevaptaki rakam/tarihler bu turdaki araç çıktılarında yoksa bir kez geri
   bildirimle yeniden ürettirilir; yine kalırsa cevap `verified=False` ile döner (CLI uyarı gösterir).
5. Kısa süreli hafıza (FR-28): checkpointer + thread_id (CLI'da SqliteSaver, `data/memory.db`).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from pathlib import Path

from langchain.agents import create_agent
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app import trace
from app.models import Category
from app.tools.numbers import find_unverified_numbers
from app.tools.rag import EmbeddingUnavailableError, TransactionIndex
from app.tools.sql_queries import Analytics

log = logging.getLogger(__name__)

RECURSION_LIMIT = 12
MAX_REGENERATIONS = 1
HISTORY_FOR_CLASSIFIER = 6  # sınıflandırıcıya verilen son mesaj sayısı
OUT_OF_SCOPE_ANSWER = (
    "Bu soruya cevap veremiyorum. Yalnızca yüklediğiniz kredi kartı ekstrelerindeki harcamalar, "
    "abonelikler, taksitler, kart maliyetleri ve oluşturulan aylık raporlar hakkındaki soruları cevaplayabilirim."
)
REPORT_FILE_RE = re.compile(r"^(\d{4}-\d{2})\.(html|md)$")  # degerlendirme_*.md gibi dosyalar hariç


def list_report_files(reports_dir: Path) -> dict:
    """`finans rapor` ile oluşturulan aylık raporlar; en son oluşturulan önce."""
    by_month: dict[str, list[Path]] = {}
    if reports_dir.is_dir():
        for f in reports_dir.iterdir():
            m = REPORT_FILE_RE.match(f.name)
            if m and f.is_file():
                by_month.setdefault(m.group(1), []).append(f)
    reports = []
    for month, files in by_month.items():
        created = max(f.stat().st_mtime for f in files)
        reports.append({"month": month, "created_at": datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M"),
                        "files": sorted(str(f) for f in files), "_ts": created})
    reports.sort(key=lambda r: r["_ts"], reverse=True)
    for r in reports:
        del r["_ts"]
    return {"ok": True, "data": {"reports_dir": str(reports_dir), "count": len(reports), "reports": reports,
                                 "how_to_create": "finans rapor --ay YYYY-MM"}}


def period_question(months: list[str]) -> str:
    listed = ", ".join(months) if months else "henüz veri yok"
    return ("Hangi dönemi kastediyorsunuz? Bir ay (örn. 'Kasım 2026') veya ay aralığı belirtin. "
            f"Yüklü ekstre ayları: {listed}.")


KIND_TEXT = {"sayisal": "sayısal analiz", "anlamsal": "işlem arama", "karma": "arama + analiz",
             "rapor": "rapor dosyaları", "kapsam_disi": "kapsam dışı"}


class QuestionType(str, Enum):
    NUMERIC = "sayisal"
    SEMANTIC = "anlamsal"
    MIXED = "karma"
    REPORT = "rapor"
    OUT_OF_SCOPE = "kapsam_disi"


class Classification(BaseModel):
    reason: str = Field(description="Önce kısaca yaz: soru ne istiyor; soruda (takip sorusuysa önceki konuşmada) hangi "
                                    "dönem (ay/yıl/'geçen ay'), işyeri ve kategori AÇIKÇA geçiyor, hangileri yok?")
    kind: QuestionType = Field(description="Sorunun tipi")
    needs_period: bool = Field(
        description="true YALNIZCA soru harcama tutarı/toplamı istiyor ve soruda (takip sorusuysa önceki konuşmada) "
                    "hiçbir dönem ifadesi (ay, yıl, 'YYYY-MM', 'bu ay', 'geçen ay'), işyeri veya kategori adı yoksa "
                    "(ör. 'ne kadar harcadım?'). Abonelik, anomali, taksit, rapor sorularında false.")


CLASSIFIER_PROMPT = (
    "Kullanıcının kredi kartı harcamalarıyla ilgili sorusunu sınıflandır:\n"
    "- sayisal: tutar, toplam, karşılaştırma, değişim, en çok, taksit yükü, kart maliyeti, abonelik listesi, "
    "anomali gibi hesaplama/analiz gerektiren sorular.\n"
    "- anlamsal: belirli tür/temadaki işlemleri bulma ('kahve harcamalarım neler', 'hangi platformlara ödeme yaptım') "
    "gibi içerik arama soruları.\n"
    "- karma: hem işlem bulma hem hesaplama gerektiren ('kahveye toplam ne kadar harcadım').\n"
    "- rapor: daha önce oluşturulan aylık rapor DOSYALARI hakkında sorular ('en son hangi raporu çıkardın', "
    "'hangi ayların raporu var', 'Kasım raporu ne zaman oluşturuldu', 'rapor nerede'). Rapordaki harcama "
    "rakamlarını soruyorsa ('Kasım raporunda toplam harcama ne kadar') → sayisal.\n"
    "- kapsam_disi: harcama verisiyle ilgisiz sorular (yatırım/borsa tavsiyesi, genel sohbet, hava durumu, "
    "kod yazma vb.).\n"
    "Önceki konuşma verilmişse takip sorularını ('peki geçen ay?') önceki konuya göre sınıflandır.\n"
    "ÖNEMLİ: Abonelik, mükerrer abonelik, anormal işlem, taksit ve kart maliyeti (aidat/faiz) kavramları metinde "
    "aranarak değil analizle (kodla) tespit edilir; bu konulardaki sorular 'hangi', 'neler' diye listelense de, "
    "belirli bir ay için sorulsa da HER ZAMAN sayisal.\n"
    "ÖNEMLİ: Soru bir harcama kategorisine (" + ", ".join(c.value for c in Category) + ") veya adı verilen bir "
    "işyerine (ör. 'Migros', 'Netflix') ait tutar/toplam soruyorsa bu doğrudan hesaplanabilir → sayisal. "
    "anlamsal/karma yalnızca tema bir kategoriye denk gelmiyorsa ve işyerleri önce aranmalıysa ('kahve', "
    "'uçak bileti', 'dizi platformları') kullanılır.\n"
    "needs_period: Soru harcama tutarı/toplamı istiyor ama hiçbir dönem, işyeri veya kategori belirtmiyorsa "
    "true. Örnekler: 'Ne kadar harcadım?' → true; 'Toplam harcamam ne kadar?' → true; 'Kasımda ne kadar "
    "harcadım?' → false; 'Starbucks'a ne kadar harcadım?' → false; 'Mükerrer aboneliğim var mı?' → false; "
    "önceki konuşmada ay geçtiyse ('peki toplam ne kadar?') → false; rapor sorularında → false."
)


def llm_classify(messages: list[tuple[str, str]]) -> Classification:
    from app.llm import get_chat_model

    return get_chat_model(max_tokens=1500).with_structured_output(Classification, method="json_schema").invoke(messages)


@dataclass
class SupervisorAnswer:
    answer: str
    kind: QuestionType
    tools_used: list[str] = field(default_factory=list)
    tool_outputs: list = field(default_factory=list)
    unverified_numbers: list[str] = field(default_factory=list)
    attempts: int = 0

    @property
    def verified(self) -> bool:
        return not self.unverified_numbers


def system_prompt(today: date, months: list[str]) -> str:
    return (
        "Sen kişisel finans asistanının Supervisor agent'ısın. Kullanıcının kredi kartı ekstreleriyle ilgili "
        "sorularını uzman araçlara yönlendirip cevapları birleştirirsin. Türkçe cevap ver.\n"
        f"Bugün: {today:%Y-%m-%d}. Yüklü veri ayları (ekstre ayları): {', '.join(months) or 'yok'}.\n"
        "ARAÇLAR:\n"
        "- [soru tipi: ...] ipucundaki aracı kullan: sayisal → ask_analyst; tutar/toplam soruları HER ZAMAN "
        "ask_analyst ile cevaplanır.\n"
        "- ask_analyst: tutar, toplam, değişim, en çok harcanan, abonelik, anomali, taksit, kart maliyeti gibi "
        "sayısal sorular. Soruyu eksiksiz ve açık gönder: 'geçen ay', 'bu ay', 'peki önceki ay?' gibi ifadeleri "
        "konuşma geçmişine ve veri aylarına göre açık 'YYYY-MM' ayına çevir.\n"
        "- search_transactions: belirli tür/temadaki veya adı verilen işyerine ait işlemleri bulur; toplam/tutar "
        "HESAPLAMAZ (toplam gerekiyorsa ayrıca ask_analyst kullan). Arama agent'ı "
        "soruyu kendisi planlar, ilgisiz sonuçları eler ve gerekirse yeniden arar. Soruyu doğal dilde, eksiksiz ve "
        "dönemi açık 'YYYY-MM' ile gönder (ör. 'Ağustos 2026 (2026-08) ekstresindeki taksi harcamaları'). Sonuç "
        "yoksa veya note varsa bunu kullanıcıya aktar.\n"
        "- list_reports: oluşturulmuş aylık rapor dosyaları (ay, oluşturulma zamanı, dosya yolu; en yeni önce). "
        "Rapor yoksa yeni rapor komutunu (how_to_create) söyle.\n"
        "KURALLAR:\n"
        "- Abonelik, mükerrer abonelik, anomali, taksit, kart maliyeti gibi sorularda dönem yoksa tüm yüklü "
        "veriyle ask_analyst'e sor; kullanıcıya dönem sorma.\n"
        "- ask_analyst ve search_transactions birlikte kullanıldıysa liste ve tutarlarda ask_analyst cevabı esastır; "
        "arama sonucunda olmayan bir kalemi analist veriyorsa onu da yaz.\n"
        "- Cevabı YALNIZCA araç çıktılarına dayandır. Rakamları araç çıktısından aynen al; kendin toplama, oran, "
        "yıllık tutar vb. hesaplama. Hesap gerekiyorsa ask_analyst'e sor.\n"

        "- Veri yoksa 'Bu bilgi yüklenen ekstrelerde yok' de; tahmin yapma.\n"
        "- Cevabın sonunda 'Dayanak:' başlığıyla kullandığın işlemleri (tarih, işyeri, tutar) veya analizi belirt.\n"
        "- Yatırım tavsiyesi verme. Düşünme sürecini yazma. Tool mesajları araç çıktısıdır, kullanıcı mesajı değildir.\n"
        "- Tutarları '1.234,56 TL', tarihleri 'YYYY-AA-GG' biçiminde yaz."
    )


class SupervisorAgent:
    def __init__(self, analytics: Analytics, index: TransactionIndex | None, model=None, checkpointer=None,
                 classifier: Callable[[list[tuple[str, str]]], Classification] = llm_classify,
                 analyst=None, today: date | None = None, reports_dir: Path | None = None) -> None:
        from langgraph.checkpoint.memory import InMemorySaver

        from app.agents.analyst import AnalystAgent
        from app.llm import get_chat_model

        self.today = today or date.today()
        if reports_dir is None:
            from app.config import get_settings

            reports_dir = get_settings().reports_dir
        self.reports_dir = Path(reports_dir)
        self.classify_llm = classifier
        self.analyst = analyst or AnalystAgent(analytics, model=model, today=self.today)
        from app.agents.searcher import SearchAgent

        self.index = index
        self._turn_outputs: list = []
        coverage = analytics.data_coverage()["data"]
        months = coverage["months"]
        self.searcher = (SearchAgent(index, months, [(c["bank"], c["card"]) for c in coverage["cards"]],
                                     today=self.today) if index is not None else None)
        self.context_facts = {"data_months": months, "today": self.today.isoformat()}  # sistem talimatındaki bilgiler
        self.agent = create_agent(
            model=model or get_chat_model(max_tokens=4000),
            tools=self._tools(),
            system_prompt=system_prompt(self.today, months),
            checkpointer=checkpointer or InMemorySaver(),
        )

    # ------------------------------------------------------------ araçlar (agents as tools)
    def _tools(self) -> list:
        sup = self

        @tool
        def ask_analyst(question: str) -> str:
            """Sayısal soruları (tutar, toplam, değişim, en çok harcanan, abonelik, anomali, taksit, kart maliyeti)
            SQL analiz araçlarını kullanan Analist agent'a iletir. Soruyu açık ay bilgisiyle (YYYY-MM) yaz."""
            result = sup.analyst.ask(question)
            payload = {"answer": result.answer, "verified": result.verified,
                       "evidence_txn_ids": result.evidence_ids, "analyst_tool_outputs": result.tool_outputs}
            sup._turn_outputs.append(payload)
            # Supervisor'a analistin cevabı + doğrulama durumu gider (ham çıktılar post-check için saklanır)
            return json.dumps({k: payload[k] for k in ("answer", "verified", "evidence_txn_ids")}, ensure_ascii=False)

        @tool
        def search_transactions(question: str) -> str:
            """İşlem arama agent'ı: belirli tür/temadaki ('kahve', 'uçak bileti') veya adı verilen işyerine ait
            işlemleri bulur; ilgisiz sonuçları kendisi eler. question: doğal dilde, dönemi açık 'YYYY-MM' ile."""
            if sup.searcher is None:
                result = {"ok": False, "error": "Anlamsal arama indeksi kullanılamıyor (embedding modeli kapalı)."}
            else:
                try:
                    result = sup.searcher.search(question).to_tool_output()
                except EmbeddingUnavailableError as exc:
                    result = {"ok": False, "error": f"Anlamsal arama şu an kullanılamıyor: {exc}"}
            sup._turn_outputs.append(result)
            return json.dumps(result, ensure_ascii=False)

        @tool
        def list_reports() -> str:
            """Oluşturulmuş aylık rapor dosyalarını listeler: ay (YYYY-MM), oluşturulma zamanı, dosya yolları;
            en son oluşturulan önce. 'En son hangi raporu çıkardın', 'hangi ayların raporu var' gibi sorular için."""
            result = list_report_files(sup.reports_dir)
            sup._turn_outputs.append(result)
            return json.dumps(result, ensure_ascii=False)

        return [ask_analyst, search_transactions, list_reports]

    # ------------------------------------------------------------ sınıflandırma
    def _history(self, config: dict) -> list[tuple[str, str]]:
        state = self.agent.get_state(config)
        messages = state.values.get("messages", []) if state and state.values else []
        convo = [m for m in messages if m.type in ("human", "ai") and str(m.content).strip()]
        return [("user" if m.type == "human" else "assistant", str(m.content)[:500])
                for m in convo[-HISTORY_FOR_CLASSIFIER:]]

    def classify(self, question: str, config: dict) -> Classification:
        history = self._history(config)
        context = "\n".join(f"{role}: {text}" for role, text in history)
        prompt = (f"ÖNCEKİ KONUŞMA:\n{context}\n\n" if context else "") + f"SORU: {question}"
        return self.classify_llm([("system", CLASSIFIER_PROMPT), ("user", prompt)])

    # ------------------------------------------------------------ soru
    def ask(self, question: str, thread_id: str) -> SupervisorAnswer:
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}
        trace.emit(trace.SUPERVISOR, f"Kullanıcı soruyor: “{question}”. Önce soruyu sınıflandırıyorum.")
        classification = self.classify(question, config)
        kind = classification.kind
        trace.emit(trace.SUPERVISOR, f"{classification.reason} → soru tipi: {KIND_TEXT[kind.value]}.")
        needs_period = classification.needs_period
        log.info("soru tipi: %s, dönem eksik: %s — %s", kind.value, needs_period, classification.reason)
        fixed = None
        if kind is QuestionType.OUT_OF_SCOPE:
            fixed = OUT_OF_SCOPE_ANSWER
            trace.emit(trace.SUPERVISOR, "Ekstre verisiyle ilgisiz; analiz yapmadan kibarca reddediyorum.")
        elif needs_period:  # doc §12.3: belirsiz soru → hangi dönem olduğunu sor (rakam verme)
            fixed = period_question(self.context_facts["data_months"])
            trace.emit(trace.SUPERVISOR, "Dönem belirtilmemiş; tahmin yürütmek yerine hangi dönem olduğunu soruyorum.")
        if fixed is not None:
            # Hafızaya da yaz ki takip sorularında ("Kasım") bağlam korunsun
            self.agent.update_state(config, {"messages": [("user", question), ("assistant", fixed)]})
            return SupervisorAnswer(fixed, kind)

        self._turn_outputs = []
        hint = {"sayisal": "ask_analyst kullan", "anlamsal": "search_transactions kullan",
                "karma": "önce search_transactions ile işlemleri bul, tutar/toplam için ask_analyst kullan",
                "rapor": "list_reports kullan"}[kind.value]
        message = f"{question}\n\n[soru tipi: {kind.value} → {hint}]"
        answer = SupervisorAnswer("", kind)
        trace.emit(trace.SUPERVISOR, f"Uygun uzmana yönlendiriyorum ({hint}).")
        run_config = {**config, "callbacks": [trace.ToolTrace()]}
        for attempt in range(1, MAX_REGENERATIONS + 2):
            before = len(self.agent.get_state(config).values.get("messages", []))
            result = self.agent.invoke({"messages": [("user", message)]}, config=run_config)
            new = result["messages"][before:]
            answer.tools_used += [c["name"] for m in new for c in (getattr(m, "tool_calls", None) or [])]
            answer.answer = str(result["messages"][-1].content).strip()
            answer.attempts = attempt
            answer.tool_outputs = list(self._turn_outputs)
            answer.unverified_numbers = find_unverified_numbers(
                answer.answer, self._turn_outputs + [question, self.context_facts])
            log.info("supervisor deneme %d: araçlar=%s doğrulanamayan=%s", attempt, answer.tools_used,
                     answer.unverified_numbers)
            if answer.verified:
                trace.emit(trace.SUPERVISOR, "Cevaptaki rakam ve tarihleri araç çıktılarıyla karşılaştırdım: hepsi doğrulandı.")
                break
            trace.emit(trace.SUPERVISOR, "Cevapta araç çıktısında olmayan rakam var ("
                       + ", ".join(answer.unverified_numbers)
                       + (") → cevabı yeniden yazdırıyorum." if attempt <= MAX_REGENERATIONS else ") → uyarıyla gösterilecek."))
            message = ("[SİSTEM KONTROLÜ — kullanıcı mesajı değil] Cevabındaki şu rakam/tarihler araç "
                       "çıktılarında yok: " + ", ".join(answer.unverified_numbers)
                       + ". Hesaplama yapmadan, yalnızca araç çıktılarındaki rakamlarla cevabı yeniden yaz; "
                       "gerekirse ask_analyst'e sor. Cevapta bu kontrolden, düzeltmeden veya özür dilemekten "
                       "bahsetme; doğrudan kullanıcıya verilecek nihai cevabı yaz.")
        return answer
