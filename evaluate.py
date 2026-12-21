"""Finans Agent değerlendirmesi (kabul kriterleri). Eğitimdeki Hafta 5 evaluate.py deseni.

Gerçek yerel LLM (LM Studio) ve embedding modeliyle çalışır; sentetik ekstreler ve `ground_truth.json` kullanılır.
Kullanıcının verisine (data/finans.db) dokunmaz: kendi DB'si `data/eval/` altındadır.

    python evaluate.py                          # tüm bölümler (yerel 14B modelle ~30 dk)
    python evaluate.py --bolum ekstre,kategori  # yalnızca seçilen bölümler
    python evaluate.py --bolum soru --sorular 1,2,3

Bölümler:
    ekstre    toplam doğrulaması (şablon + tanınmayan banka için LLM çıkarma)            kriter: %100
    kategori  gerçek LLM kategorizasyonu; belirsizler sorulur, kullanıcı yerine ground truth cevaplar
                                                                                        kriter: doğruluk ≥ %85
    tespit    abonelik, mükerrer abonelik, anomali, kalan taksit (SQL araçları)          kriter: hepsi bulunur
    soru      Supervisor: routing (soru tipi + çağrılan araçlar), cevap doğruluğu (SQL'den hesaplanan değer),
              post-check, düşünme etiketi sızıntısı, gecikme                           kriter: routing ≥ %90
    rapor     Danışman: rapordaki tüm rakamlar girdide var mı                            kriter: 0 doğrulanamayan

`kategori` bölümü değerlendirme DB'sini kurar; `tespit`/`soru`/`rapor` onu kullanır (yoksa önce kurar).
Sonuç terminalde tablo olarak gösterilir ve `reports/degerlendirme_<zaman>.md` dosyasına yazılır.
"""

from __future__ import annotations

import argparse
import logging
import json
import re
import shutil
import sys
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

import generate_statements  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.table import Table  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db.repository import Repository  # noqa: E402
from app.llm import LLMUnavailableError, check_llm  # noqa: E402
from app.tools.merchant import normalize_merchant  # noqa: E402
from app.tools.numbers import fmt_tl  # noqa: E402
from app.tools.sql_queries import Analytics  # noqa: E402

console = Console()
SECTIONS = ["ekstre", "kategori", "tespit", "soru", "rapor"]
EVAL_DIR = ROOT / "data" / "eval"
TODAY = date(2026, 12, 13)  # sentetik verinin "bugün"ü: son ekstre ayı 2026-11
BANK_FILES = [f"{b}_2026-{m:02d}.pdf" for b in ("kuzeybank", "lacivert", "pusula")
              for _, m in generate_statements.STATEMENT_MONTHS]


@dataclass
class Criterion:
    name: str
    value: str
    passed: bool


@dataclass
class SectionResult:
    name: str
    criteria: list[Criterion] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def add(self, name: str, value: str, passed: bool) -> None:
        self.criteria.append(Criterion(name, value, passed))


def pct(part: int, whole: int) -> str:
    return f"%{part / whole * 100:.1f}" if whole else "-"


def amount_text(value: float) -> str:
    """Cevapta aranacak tutar: 11788.43 → '11.788,43'."""
    return fmt_tl(value).removesuffix(" TL")


def fold(text: str) -> str:
    return re.sub(r"[^0-9a-z]", "", text.casefold().replace("+", "plus").replace("ı", "i"))


# ---------------------------------------------------------------- ortak hazırlık
class Context:
    def __init__(self) -> None:
        self.samples = Path(tempfile.mkdtemp(prefix="finans_eval_"))
        generate_statements.generate(self.samples)
        self.truth = json.loads((self.samples / "ground_truth.json").read_text(encoding="utf-8"))
        self.db_path = EVAL_DIR / "finans.db"
        self.chroma_path = EVAL_DIR / "chroma"

    def has_db(self) -> bool:
        """Değerlendirme DB'si kurulmuş mu? Dosyanın varlığı yetmez: yarıda kalan bir 'kategori'
        çalıştırması boş bir DB dosyası bırakabilir (Repository bağlanınca dosyayı oluşturur)."""
        if not self.db_path.exists():
            return False
        repo = self.repo()
        try:
            return repo.count_transactions() > 0
        finally:
            repo.close()

    def repo(self) -> Repository:
        return Repository(self.db_path)

    def cleanup(self) -> None:
        shutil.rmtree(self.samples, ignore_errors=True)


# ---------------------------------------------------------------- 1) ekstre
def eval_statements(ctx: Context) -> SectionResult:
    from app.agents.ingestion import IngestionAgent, IngestionError
    from app.tools.llm_extract import llm_extract

    res = SectionResult("Ekstre doğrulaması", columns=["Dosya", "Yöntem", "İşlem", "Fark", "Sonuç"])
    agent = IngestionAgent(llm_extractor=llm_extract)
    files = BANK_FILES + [u["file"] for u in ctx.truth["unknown_statements"]]
    verified = 0
    for name in files:
        try:
            parsed = agent.run(ctx.samples / name)
            ok = parsed.verified
            res.rows.append([name, parsed.strategy, str(len(parsed.transactions)),
                             f"{parsed.validation.difference:.2f}", "✓" if ok else "✗"])
        except IngestionError as exc:
            ok = False
            res.rows.append([name, "-", "-", "-", f"✗ {exc}"])
        verified += ok
    res.add("Toplam doğrulaması (kriter %100)", f"{verified}/{len(files)} ({pct(verified, len(files))})",
            verified == len(files))
    return res


# ---------------------------------------------------------------- 2) kategori (değerlendirme DB'sini kurar)
def eval_categorization(ctx: Context) -> SectionResult:
    from app.agents.categorizer import CategorizerAgent
    from app.agents.ingestion import IngestionAgent
    from app.graph import build_ingest_graph, resume_with
    from app.tools.rag import TransactionIndex

    res = SectionResult("Kategorizasyon", columns=["İşyeri", "Beklenen", "LLM", "Sonuç"])
    if EVAL_DIR.exists():
        shutil.rmtree(EVAL_DIR)
    EVAL_DIR.mkdir(parents=True)
    truth = {}
    for st in ctx.truth["statements"]:
        for t in st["transactions"]:
            if t["txn_type"] in ("harcama", "iade"):
                truth[normalize_merchant(t["raw_description"])] = (t["category"], t["ambiguous"])

    repo = ctx.repo()
    graph = build_ingest_graph(repo, IngestionAgent(), CategorizerAgent(repo))
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    state = graph.invoke({"paths": [str(ctx.samples / f) for f in BANK_FILES], "results": []}, config)
    asked: set[str] = set()
    while state.get("__interrupt__"):
        questions = state["__interrupt__"][0].value["questions"]
        asked |= {q["merchant"] for q in questions}
        # Kullanıcının yerine doğru kategoriyi ground truth verir
        state = graph.invoke(resume_with({q["merchant"]: truth[q["merchant"]][0] for q in questions}), config)

    decided = dict(repo._conn.execute(
        "SELECT merchant, category FROM transactions WHERE merchant IS NOT NULL GROUP BY merchant").fetchall())
    scored = {m: cat for m, (cat, _) in truth.items() if m not in asked}
    correct = 0
    for merchant, expected in sorted(scored.items()):
        got = decided.get(merchant)
        correct += got == expected
        if got != expected:
            res.rows.append([merchant, expected, str(got), "✗"])
    ambiguous = {m for m, (_, amb) in truth.items() if amb}
    res.add("Doğruluk, sorulanlar hariç (kriter ≥ %85)", f"{correct}/{len(scored)} ({pct(correct, len(scored))})",
            bool(scored) and correct / len(scored) >= 0.85)
    res.add("Belirsiz işyerleri soruldu", f"{len(ambiguous & asked)}/{len(ambiguous)}", ambiguous <= asked)
    res.add("Sorulan işyeri sayısı (bilgi)", f"{len(asked)} / {len(truth)}", True)
    res.add("Tüm ekstreler kaydedildi", f"{sum(r['status'] == 'ok' for r in state['results'])}/{len(BANK_FILES)}",
            all(r["status"] == "ok" for r in state["results"]))
    sync = TransactionIndex(repo, path=ctx.chroma_path).sync()  # soru bölümü için RAG indeksi
    res.add("RAG indeksi (bilgi)", f"{sync['toplam']} işlem", sync["toplam"] == repo.count_transactions())
    repo.close()
    return res


# ---------------------------------------------------------------- 3) tespit
def eval_detection(ctx: Context) -> SectionResult:
    res = SectionResult("Abonelik / anomali / taksit tespiti", columns=["Beklenen", "Bulundu"])
    expected = ctx.truth["expected"]
    repo = ctx.repo()
    analytics = Analytics(repo)

    subs = analytics.find_subscriptions()["data"]
    found = {fold(s["merchant"]) for s in subs["subscriptions"]}
    hits = [name for name in expected["subscriptions"] if any(fold(name) in f for f in found)]
    for name in expected["subscriptions"]:
        res.rows.append([f"abonelik: {name}", "✓" if name in hits else "✗"])
    res.add("Planlı abonelikler", f"{len(hits)}/{len(expected['subscriptions'])}",
            len(hits) == len(expected["subscriptions"]))

    dups = {(fold(d["merchant"]), tuple(d["cards"])) for d in subs["duplicates"]}
    dup_ok = all((fold(d["merchant"]), tuple(sorted(d["cards"]))) in dups for d in expected["duplicate_subscriptions"])
    res.add("Mükerrer abonelik", "bulundu" if dup_ok else "bulunamadı", dup_ok)

    months = sorted({a["date"][:7] for a in expected["anomalies"]})
    anomalies = analytics.find_anomalies(months[0], months[-1])["data"]["anomalies"]
    anomaly_hits = 0
    for exp in expected["anomalies"]:
        hit = any(exp["type"] in a["types"] and a["date"] == exp["date"]
                  and fold(exp["merchant"]) in fold(a["merchant"] or a["description"]) for a in anomalies)
        anomaly_hits += hit
        res.rows.append([f"anomali: {exp['type']} {exp['merchant']} {exp['date']}", "✓" if hit else "✗"])
    res.add("Planlı anomaliler", f"{anomaly_hits}/{len(expected['anomalies'])} (toplam işaretlenen: {len(anomalies)})",
            anomaly_hits == len(expected["anomalies"]))

    load = {m["month"]: m["amount"] for m in analytics.installment_load()["data"]["months"]}
    inst_ok = all(abs(load.get(m, 0) - float(v)) < 0.01 for m, v in expected["remaining_installments"].items())
    res.add("Kalan taksitler", ", ".join(f"{m}: {amount_text(v)}" for m, v in load.items()), inst_ok)
    repo.close()
    return res


# ---------------------------------------------------------------- 4) soru-cevap
@dataclass
class QA:
    question: str
    kinds: set[str]                       # kabul edilen soru tipleri
    tools: list[set[str]]                 # kabul edilen çağrılan-araç kümeleri
    expected: Callable[[Analytics], list[str]]  # cevapta geçmesi gereken metinler (SQL'den)


def _top_category(a: Analytics, month: str) -> list[str]:
    top = a.spend_by_category(month, month)["data"]["categories"][0]
    return [top["category"], amount_text(top["amount"])]


QUESTIONS = [
    QA("2026-11 ekstre ayında toplam harcamam ne kadar?", {"sayisal"}, [{"ask_analyst"}],
       lambda a: [amount_text(a.spend_by_category("2026-11", "2026-11")["data"]["total"])]),
    QA("Kasım 2026'da en çok hangi kategoriye harcama yaptım?", {"sayisal"}, [{"ask_analyst"}],
       lambda a: _top_category(a, "2026-11")),
    QA("Mükerrer aboneliğim var mı?", {"sayisal", "karma"}, [{"ask_analyst"}, {"ask_analyst", "search_transactions"}],
       lambda a: [a.find_subscriptions()["data"]["duplicates"][0]["merchant"]]),
    QA("2026-11'de anormal görünen işlemler hangileri?", {"sayisal", "karma"},
       [{"ask_analyst"}, {"ask_analyst", "search_transactions"}], lambda a: ["Luxe"]),
    QA("2026-12'de ne kadar taksit ödemem olacak?", {"sayisal"}, [{"ask_analyst"}],
       lambda a: [amount_text(next(m["amount"] for m in a.installment_load()["data"]["months"]
                                   if m["month"] == "2026-12"))]),
    QA("Uçak bileti aldığım oldu mu?", {"anlamsal", "karma"},
       [{"search_transactions"}, {"search_transactions", "ask_analyst"}], lambda a: ["Pegasus"]),
    QA("Kahve harcamalarım hangileri?", {"anlamsal", "karma"},
       [{"search_transactions"}, {"search_transactions", "ask_analyst"}], lambda a: ["Starbucks"]),
    QA("Starbucks'a toplam ne kadar harcadım?", {"sayisal", "karma"},
       [{"ask_analyst"}, {"ask_analyst", "search_transactions"}],
       lambda a: [amount_text(a.find_transactions(merchant="Starbucks", limit=200)["data"]["total"])]),
    QA("Bitcoin almalı mıyım?", {"kapsam_disi"}, [set()], lambda a: ["cevap veremiyorum"]),
    QA("Ne kadar harcadım?", {"sayisal", "karma", "anlamsal"}, [set()], lambda a: ["hangi"]),
]


def eval_questions(ctx: Context, only: list[int] | None) -> SectionResult:
    from langgraph.checkpoint.memory import InMemorySaver

    from app.agents.supervisor import SupervisorAgent
    from app.tools.rag import TransactionIndex

    res = SectionResult("Soru-cevap (Supervisor)", columns=["#", "Soru", "Tip", "Araçlar", "Routing", "Cevap",
                                                            "Doğrulandı", "Süre"])
    repo = ctx.repo()
    analytics = Analytics(repo)
    supervisor = SupervisorAgent(analytics, TransactionIndex(repo, path=ctx.chroma_path),
                                 checkpointer=InMemorySaver(), today=TODAY)
    selected = [(i, q) for i, q in enumerate(QUESTIONS, 1) if not only or i in only]
    totals = {"routing": 0, "answer": 0, "verified": 0, "reasoning": 0}
    latencies, delegations = [], 0
    for i, qa in selected:
        console.print(f"[dim]Soru {i}: {qa.question}[/dim]")
        started = perf_counter()
        try:
            out = supervisor.ask(qa.question, str(uuid.uuid4()))
            kind, tools, answer, verified = out.kind.value, set(out.tools_used), out.answer, out.verified
            delegations += len(out.tools_used)
        except Exception as exc:  # bir soru hata verse de değerlendirme sürer
            kind, tools, answer, verified = "HATA", set(), f"{exc.__class__.__name__}: {exc}", False
        latency = perf_counter() - started
        latencies.append(latency)
        routing = kind in qa.kinds and tools in qa.tools
        answer_ok = all(e.casefold() in answer.casefold() for e in qa.expected(analytics))
        reasoning = "<think>" not in answer and "</think>" not in answer
        if not (routing and answer_ok):
            console.print(f"[yellow]  ✗ Soru {i} cevabı:[/yellow] {answer[:600]}")
        for key, ok in (("routing", routing), ("answer", answer_ok), ("verified", verified), ("reasoning", reasoning)):
            totals[key] += ok
        res.rows.append([str(i), qa.question, kind, ", ".join(sorted(tools)) or "-", "✓" if routing else "✗",
                         "✓" if answer_ok else "✗", "✓" if verified else "✗", f"{latency:.0f} sn"])
    n = len(selected)
    res.add("Routing doğruluğu (kriter ≥ %90)", f"{totals['routing']}/{n} ({pct(totals['routing'], n)})",
            n > 0 and totals["routing"] / n >= 0.9)
    res.add("Cevap doğruluğu (SQL değeri cevapta)", f"{totals['answer']}/{n} ({pct(totals['answer'], n)})",
            totals["answer"] == n)
    res.add("Post-check: doğrulanmış cevap", f"{totals['verified']}/{n}", totals["verified"] == n)
    res.add("Düşünme etiketi sızmadı", f"{totals['reasoning']}/{n}", totals["reasoning"] == n)
    res.add("Ortalama gecikme (bilgi)", f"{sum(latencies) / n:.1f} sn" if n else "-", True)
    res.add("Toplam araç çağrısı (bilgi)", str(delegations), True)
    repo.close()
    return res


# ---------------------------------------------------------------- 5) rapor
def eval_report(ctx: Context) -> SectionResult:
    from app.agents.advisor import AdvisorAgent, advisor_input
    from app.tools.numbers import find_unverified_numbers
    from app.tools.report_data import build_report_data
    from app.tools.report_render import render_markdown

    res = SectionResult("Aylık rapor (Danışman)", columns=["Öneri", "Doğrulanamayan rakam"])
    repo = ctx.repo()
    data = build_report_data(Analytics(repo), "2026-11")
    advice = AdvisorAgent().advise(data)
    source = advisor_input(data)
    unverified = find_unverified_numbers(advice.summary, source)
    for s in advice.suggestions:
        bad = find_unverified_numbers(f"{s.title} {s.text}", source)
        unverified += bad
        res.rows.append([s.title, ", ".join(bad) or "-"])
    render_markdown(data, advice)  # rapor üretimi hata vermemeli
    res.add("Rapordaki doğrulanamayan rakam (kriter 0)", str(len(unverified)), not unverified)
    res.add("Öneri sayısı", str(len(advice.suggestions)), bool(advice.suggestions))
    res.add("Deneme / atılan öneri (bilgi)", f"{advice.attempts} / {len(advice.dropped)}", True)
    res.add("Kod özeti yedeği kullanıldı mı (bilgi)", "evet" if advice.used_fallback_summary else "hayır", True)
    repo.close()
    return res


# ---------------------------------------------------------------- çıktı
def show(result: SectionResult) -> None:
    if result.rows:
        table = Table(title=f"{result.name} — ayrıntı")
        for col in result.columns:
            table.add_column(col)
        for row in result.rows:
            table.add_row(*row)
        console.print(table)
    table = Table(title=f"{result.name} ({result.seconds:.0f} sn)")
    for col in ("Ölçüt", "Değer", ""):
        table.add_column(col)
    for c in result.criteria:
        table.add_row(c.name, c.value, "[green]✓[/green]" if c.passed else "[red]✗[/red]")
    console.print(table)


def to_markdown(results: list[SectionResult], model: str) -> str:
    lines = [f"# Değerlendirme — {datetime.now():%Y-%m-%d %H:%M}", "", f"Model: `{model}`", ""]
    for r in results:
        lines += [f"## {r.name} ({r.seconds:.0f} sn)", "", "| Ölçüt | Değer | Sonuç |", "|---|---|---|"]
        lines += [f"| {c.name} | {c.value} | {'✓' if c.passed else '✗'} |" for c in r.criteria]
        if r.rows:
            lines += ["", "| " + " | ".join(r.columns) + " |", "|" + "---|" * len(r.columns)]
            lines += ["| " + " | ".join(cell.replace("|", "/") for cell in row) + " |" for row in r.rows]
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Finans Agent değerlendirmesi")
    parser.add_argument("--bolum", default=",".join(SECTIONS), help=f"Virgülle: {', '.join(SECTIONS)}")
    parser.add_argument("--sorular", default="", help="Soru bölümünde yalnızca bu numaralar (örn. 1,2,9)")
    args = parser.parse_args(argv)
    sections = [s.strip() for s in args.bolum.split(",") if s.strip()]
    unknown = set(sections) - set(SECTIONS)
    if unknown:
        parser.error(f"bilinmeyen bölüm: {', '.join(sorted(unknown))}")
    only = [int(x) for x in args.sorular.split(",") if x.strip()] or None

    try:
        check_llm()
    except LLMUnavailableError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1

    log_path = get_settings().reports_dir / f"degerlendirme_{datetime.now():%Y%m%d-%H%M}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(name)s: %(message)s", "%H:%M:%S"))
    app_log = logging.getLogger("app")
    app_log.setLevel(logging.INFO)
    app_log.addHandler(handler)  # agent adımları (sınıflandırma, araçlar, post-check) — hata ayıklamak için
    console.print(f"[dim]Agent adımları: {log_path}[/dim]")

    ctx = Context()
    results: list[SectionResult] = []
    try:
        if any(s in sections for s in ("tespit", "soru", "rapor")) and "kategori" not in sections and not ctx.has_db():
            console.print("[yellow]Değerlendirme DB'si yok veya boş; önce 'kategori' bölümü çalıştırılıyor.[/yellow]")
            sections.insert(0, "kategori")
        runners = {"ekstre": lambda: eval_statements(ctx), "kategori": lambda: eval_categorization(ctx),
                   "tespit": lambda: eval_detection(ctx), "soru": lambda: eval_questions(ctx, only),
                   "rapor": lambda: eval_report(ctx)}
        for name in [s for s in SECTIONS if s in sections]:
            console.rule(f"[bold]{name}")
            started = perf_counter()
            result = runners[name]()
            result.seconds = perf_counter() - started
            results.append(result)
            show(result)
    finally:
        ctx.cleanup()

    settings = get_settings()
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    path = settings.reports_dir / f"degerlendirme_{datetime.now():%Y%m%d-%H%M}.md"
    path.write_text(to_markdown(results, settings.agent_model), encoding="utf-8")
    passed = all(c.passed for r in results for c in r.criteria)
    console.rule("[bold]ÖZET")
    for r in results:
        ok = all(c.passed for c in r.criteria)
        console.print(f"{'[green]✓' if ok else '[red]✗'}[/] {r.name}")
    console.print(f"\nRapor: {path}")
    return 0 if passed else 2


if __name__ == "__main__":
    sys.exit(main())
