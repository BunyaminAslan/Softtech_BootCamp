"""Terminal arayüzü (Typer + Rich).  Kullanım: finans yukle data/samples/*.pdf"""

from __future__ import annotations

import glob
import logging
import uuid
from pathlib import Path

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.prompt import Confirm, Prompt
from rich.table import Table

from app.agents.advisor import AdvisorAgent
from app.agents.categorizer import SPEND_CATEGORIES, CategorizerAgent
from app.agents.ingestion import IngestionAgent
from app.agents.rule_manager import RecategorizePlan, RuleManager, RuleNotFoundError
from app.config import get_settings
from app.db.repository import Repository
from app.graph import build_ingest_graph, resume_with
from app.llm import LLMUnavailableError, check_llm
from app.tools.llm_extract import llm_extract
from app.tools.report_data import NoDataError, build_report_data
from app.tools.report_html import render_html
from app.tools.report_render import render_markdown
from app.tools.numbers import fmt_tl
from app.tools.rag import EmbeddingUnavailableError, TransactionIndex, sync_index
from app.tools.sql_queries import MONTH_RE, Analytics
from app.ui import agent_steps, enable_windows_ansi, typewrite

app = typer.Typer(help="Finans Agent — kredi kartı ekstre analisti", no_args_is_help=True)
enable_windows_ansi()  # Console oluşturulmadan önce: renkler ANSI ile, yazma efekti her konsolda
console = Console()

STATUS_TEXT = {
    "ok": "[green]Doğrulandı[/green]",
    "unverified": "[red]Doğrulanmadı[/red]",
    "duplicate": "[yellow]Zaten yüklü, atlandı[/yellow]",
    "error": "[red]Hata[/red]",
}


def _expand(paths: list[str]) -> list[Path]:
    """Windows kabuğu glob'u açmadığı için desenleri burada açarız."""
    result: list[Path] = []
    for p in paths:
        matches = sorted(glob.glob(p))
        result.extend(Path(m) for m in matches) if matches else result.append(Path(p))
    return result


VERBOSE_FLAGS = ("-v", "--verbose")


def hoist_verbose(argv: list[str]) -> list[str]:
    """`-v/--verbose` genel bir seçenektir (`finans -v rapor`). Kullanıcı komuttan sonra da yazabilsin diye
    (`finans rapor --ay 2026-11 -v`) bayrağı komut adının önüne taşır. `--` sonrasındaki argümanlara dokunmaz."""
    end = argv.index("--") if "--" in argv else len(argv)
    flags = [a for a in argv[:end] if a in VERBOSE_FLAGS]
    if not flags:
        return argv
    return ["--verbose"] + [a for a in argv[:end] if a not in VERBOSE_FLAGS] + argv[end:]


def run() -> None:
    """`finans` komutunun giriş noktası (pyproject [project.scripts])."""
    import sys

    app(args=hoist_verbose(sys.argv[1:]), prog_name="finans")


@app.callback()
def main(verbose: bool = typer.Option(False, "--verbose", "-v", help="Agent adımlarını göster")) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(name)s: %(message)s")
    for noisy in ("httpx", "httpcore", "openai", "pdfminer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _print_categories() -> None:
    console.print("\nKategoriler:")
    for i, cat in enumerate(SPEND_CATEGORIES, 1):
        console.print(f"  {i:2d}. {cat.value}")


def _parse_category(value: str) -> str | None:
    """Numara ('4') veya ad ('Giyim') → kategori adı; geçersizse None."""
    value = value.strip()
    if value.isdigit() and 1 <= int(value) <= len(SPEND_CATEGORIES):
        return SPEND_CATEGORIES[int(value) - 1].value
    return next((c.value for c in SPEND_CATEGORIES if c.value.casefold() == value.casefold()), None)


def _ask_questions(questions: list[dict]) -> dict[str, str | None]:
    """FR-14: belirsiz merchant'lar tek listede gösterilir, sonra tek tek cevaplanır."""
    console.print(f"\n[bold]{len(questions)} işyeri için kategoriden emin olunamadı.[/bold]")
    table = Table(show_lines=True)
    for col in ("#", "İşyeri", "Örnek işlem(ler)", "Öneri"):
        table.add_column(col)
    for i, q in enumerate(questions, 1):
        examples = "\n".join(f"{d}  {desc}  {amt} TL" for d, desc, amt in q["examples"])
        suggestion = f"{q['suggestion']} (%{q['confidence'] * 100:.0f})" if q["suggestion"] else "-"
        table.add_row(str(i), q["display"], examples, suggestion)
    console.print(table)

    _print_categories()
    console.print("[dim]Numara girin · Enter: öneriyi kabul et · 0: atla (Diğer atanır, kural kaydedilmez)[/dim]")

    answers: dict[str, str | None] = {}
    for i, q in enumerate(questions, 1):
        while True:
            raw = Prompt.ask(f"[{i}/{len(questions)}] {q['display']}", default="", show_default=False).strip()
            if raw == "":
                answers[q["merchant"]] = q["suggestion"]
                break
            if raw == "0":
                answers[q["merchant"]] = None
                break
            if raw.isdigit() and 1 <= int(raw) <= len(SPEND_CATEGORIES):
                answers[q["merchant"]] = SPEND_CATEGORIES[int(raw) - 1].value
                break
            console.print("[red]Geçersiz seçim.[/red]")
    return answers


@app.command("yukle")
def load(paths: list[str] = typer.Argument(..., help="Ekstre PDF dosyaları")) -> None:
    """Ekstreleri okur, doğrular, maskeler, kategorize eder ve kaydeder."""
    try:
        check_llm()
    except LLMUnavailableError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    repo = Repository(get_settings().db_path)
    graph = build_ingest_graph(repo, IngestionAgent(llm_extractor=llm_extract), CategorizerAgent(repo))
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    files = [str(p) for p in _expand(paths)]
    with console.status(f"{len(files)} ekstre işleniyor (okuma, doğrulama, kategorizasyon)..."):
        state = graph.invoke({"paths": files, "results": []}, config)
    while state.get("__interrupt__"):
        questions = state["__interrupt__"][0].value["questions"]
        answers = _ask_questions(questions)
        with console.status("Kaydediliyor..."):
            state = graph.invoke(resume_with(answers), config)

    table = Table(title="Ekstre yükleme sonucu")
    for col in ("Dosya", "Banka", "Kart", "Dönem", "İşlem", "Durum"):
        table.add_column(col)
    for r in state["results"]:
        status = STATUS_TEXT[r["status"]] + (f" {r['message']}" if r.get("message") else "")
        table.add_row(r["file"], r.get("bank", "-"), f"*{r['card']}" if r.get("card") else "-",
                      r.get("period", "-"), str(r.get("txn_count", "-")), status)
        for note in r.get("notes", []):
            logging.getLogger("ingestion").info("%s: %s", r["file"], note)
    console.print(table)
    if stats := state.get("stats"):
        console.print("[dim]Kategori kaynakları: " + ", ".join(f"{k}={v}" for k, v in stats.items()) + "[/dim]")
    _sync_rag(repo)
    repo.close()


# ---------------------------------------------------------------- rapor (FR-22–24)
@app.command("rapor")
def report(
    ay: str = typer.Option(..., "--ay", help="Rapor ayı, YYYY-MM (örn. 2026-11)"),
    oneri: bool = typer.Option(True, "--oneri/--oneri-yok", help="LLM ile tasarruf önerileri üret"),
) -> None:
    """Seçilen ayın raporunu terminalde gösterir; reports/YYYY-MM.html ve .md olarak kaydeder."""
    if not MONTH_RE.match(ay):
        console.print("[red]--ay 'YYYY-MM' biçiminde olmalı (örn. 2026-11).[/red]")
        raise typer.Exit(code=1)
    settings = get_settings()
    repo = Repository(settings.db_path)
    analytics = Analytics(repo)
    try:
        data = build_report_data(analytics, ay)
    except NoDataError:
        months = analytics.data_coverage()["data"]["months"]
        console.print(f"[yellow]Bu ay için ekstre yok ({ay}).[/yellow] "
                      f"Mevcut aylar: {', '.join(months) if months else 'hiç veri yüklenmemiş'}")
        raise typer.Exit(code=1)

    advice, advice_error = None, None
    if oneri:
        try:
            check_llm()
            with console.status("Danışman agent tasarruf önerilerini hazırlıyor..."), agent_steps(console, settings.show_agent_steps):
                advice = AdvisorAgent().advise(data)
        except LLMUnavailableError as exc:
            advice_error = f"{exc} (rakamsal bölümler yine de hesaplandı)"
        except Exception as exc:  # LLM çıktı sınırı, bozuk JSON vb. — rapor yine üretilir
            logging.getLogger("advisor").warning("danışman hatası: %s", exc)
            advice_error = f"LLM öneri üretemedi ({exc.__class__.__name__}); rakamsal bölümler yine de hesaplandı"
    else:
        advice_error = "öneriler kapalı (--oneri-yok)"

    markdown = render_markdown(data, advice, advice_error)
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    path = settings.reports_dir / f"{ay}.md"
    path.write_text(markdown, encoding="utf-8")
    html_path = settings.reports_dir / f"{ay}.html"
    html_path.write_text(render_html(data, advice, advice_error), encoding="utf-8")
    typewrite(console, Markdown(markdown), enabled=settings.typewriter_effect)
    console.print(f"\n[green]Rapor kaydedildi:[/green] {html_path.resolve().as_uri()}  (Markdown: {path})")
    if advice and (advice.dropped or advice.used_fallback_summary):
        console.print("[yellow]Not: doğrulanamayan rakam içeren LLM metinleri rapordan çıkarıldı.[/yellow]")
    repo.close()


# ---------------------------------------------------------------- RAG indeksi / arama
def _sync_rag(repo: Repository) -> None:
    with console.status("Anlamsal arama indeksi güncelleniyor..."):
        result = sync_index(repo)
    if isinstance(result, str):
        console.print(f"[yellow]{result}[/yellow]")
    else:
        console.print("[dim]RAG indeksi: " + ", ".join(f"{k}={v}" for k, v in result.items()) + "[/dim]")


@app.command("indeks")
def reindex() -> None:
    """Anlamsal arama (RAG) indeksini veritabanıyla eşitler."""
    repo = Repository(get_settings().db_path)
    _sync_rag(repo)
    repo.close()


@app.command("ara")
def search(
    sorgu: str = typer.Argument(..., help="Doğal dilde arama, örn. 'Ağustos ayındaki taksi harcamalarım'"),
    adet: int = typer.Option(15, "-k", help="En fazla gösterilecek sonuç"),
) -> None:
    """İşlemlerde arama: LLM soruyu anlar, anlamsal aramayı planlar, sonuçları değerlendirip ilgisizleri eler."""
    from app.agents.searcher import SearchAgent

    try:
        check_llm()
    except LLMUnavailableError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    repo = Repository(get_settings().db_path)
    try:
        agent = SearchAgent.from_repo(repo, TransactionIndex(repo))
        with console.status("Arama agent'ı çalışıyor..."), agent_steps(console, get_settings().show_agent_steps):
            result = agent.search(sorgu)
    except EmbeddingUnavailableError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    finally:
        repo.close()

    for i, s in enumerate(result.searches, 1):
        filters = ", ".join(f"{k}={v}" for k, v in (("ay", ", ".join(s["months"])), ("kategori", s["category"]),
                                                    ("kart", s["card"])) if v)
        names = f" · işyeri: {', '.join(s['names'])}" if s["names"] else ""
        console.print(f"[dim]Arama {i}: \"{s['query']}\"" + (f" · {filters}" if filters else "") + names
                      + (" · kart borcu ödemeleri dahil" if s["include_debt_payments"] else "") + "[/dim]")
    if result.note:
        console.print(f"[yellow]{result.note}[/yellow]")
    if not result.results:
        console.print(f"Soruyla ilgili işlem bulunamadı ({result.candidates_seen} aday incelendi).")
    else:
        table = Table(title=f"Arama: {sorgu}",
                      caption=f"{result.candidates_seen} aday incelendi, {len(result.results)} ilgili işlem; "
                              "ilgi sırasına göre.")
        for col in ("#", "Tarih", "Ekstre ayı", "İşyeri", "Kategori", "Kart", "Tutar"):
            table.add_column(col, justify="right" if col in ("#", "Tutar") else "left")
        for i, h in enumerate(result.results[:adet], 1):
            table.add_row(str(i), h["date"], h["month"], h["merchant"] or h["description"][:30],
                          h["category"] or "-", f"*{h['card']}", fmt_tl(h["amount"]))
        console.print(table)
        if len(result.results) > adet:
            console.print(f"[dim]… ve {len(result.results) - adet} işlem daha (-k ile artırın).[/dim]")
    if result.plan and result.plan.asks_amount:
        console.print(f"[cyan]İpucu:[/cyan] Toplam/tutar hesabı için: finans sor \"{sorgu}\"")


# ---------------------------------------------------------------- soru-cevap (FR-25–28)
EXIT_WORDS = {"", "çık", "cik", "exit", "quit", "q"}


def _memory_checkpointer():
    """Kısa süreli konuşma hafızası: LangGraph SqliteSaver, data/memory.db (thread bazlı)."""
    import sqlite3

    from langgraph.checkpoint.sqlite import SqliteSaver

    path = get_settings().db_path.parent / "memory.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(str(path), check_same_thread=False))


def _print_answer(result) -> None:
    typewrite(console, Markdown(result.answer), enabled=get_settings().typewriter_effect)
    meta = f"soru tipi: {result.kind.value}"
    if result.tools_used:
        meta += " · araçlar: " + ", ".join(result.tools_used)
    console.print(f"[dim]{meta}[/dim]")
    if not result.verified:
        console.print("[yellow]⚠ Cevaptaki şu rakamlar araç çıktılarında doğrulanamadı: "
                      + ", ".join(result.unverified_numbers) + " — dikkatle değerlendirin.[/yellow]")


@app.command("sor")
def ask(soru: str | None = typer.Argument(None, help="Tek soru; verilmezse etkileşimli mod")) -> None:
    """Ekstre verisine dayalı soru-cevap (Supervisor: Analist + RAG)."""
    import uuid

    from app.agents.supervisor import SupervisorAgent

    try:
        check_llm()
    except LLMUnavailableError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    repo = Repository(get_settings().db_path)
    analytics = Analytics(repo)
    if not analytics.data_coverage()["data"]["months"]:
        console.print("[yellow]Henüz ekstre yüklenmemiş. Önce: finans yukle <pdf>[/yellow]")
        raise typer.Exit(code=1)
    try:
        index = TransactionIndex(repo)
    except Exception as exc:  # Chroma açılamazsa yalnızca sayısal sorular çalışır
        console.print(f"[yellow]Anlamsal arama kullanılamıyor: {exc}[/yellow]")
        index = None
    supervisor = SupervisorAgent(analytics, index, checkpointer=_memory_checkpointer())
    thread_id = str(uuid.uuid4())

    def one(question: str) -> None:
        with console.status("Düşünüyorum..."), agent_steps(console, get_settings().show_agent_steps):
            result = supervisor.ask(question, thread_id)
        _print_answer(result)

    try:
        if soru:
            one(soru)
            return
        console.print("[bold]Finans Agent soru-cevap[/bold] — çıkmak için boş satır veya 'çık'.")
        while True:
            try:
                question = console.input("\n[bold cyan]Soru:[/bold cyan] ").strip()
            except (KeyboardInterrupt, EOFError):
                break
            if question.casefold() in EXIT_WORDS:
                break
            one(question)
    finally:
        repo.close()


# ---------------------------------------------------------------- kurallar (FR-29)
rules_app = typer.Typer(help="Kayıtlı kategori kurallarını listele, düzenle, sil")
app.add_typer(rules_app, name="kurallar")


@rules_app.callback(invoke_without_command=True)
def rules_list(ctx: typer.Context) -> None:
    """Kuralları listeler (alt komut verilmezse)."""
    if ctx.invoked_subcommand:
        return
    repo = Repository(get_settings().db_path)
    rules = repo.list_rules()
    if not rules:
        console.print("Kayıtlı kural yok.")
        return
    table = Table(title="Kategori kuralları")
    for col in ("ID", "İşyeri kalıbı", "Kategori", "Kaynak", "Etkilenen işlem", "Tarih"):
        table.add_column(col)
    for r in rules:
        table.add_row(str(r["id"]), r["merchant_pattern"], r["category"], r["source"],
                      str(repo.count_rule_matches(r["merchant_pattern"])), r["created_at"][:16])
    console.print(table)
    console.print("[dim]Düzenle: finans kurallar duzenle <ID> · Sil: finans kurallar sil <ID>[/dim]")
    repo.close()


def _finish_plan(manager: RuleManager, plan: RecategorizePlan) -> None:
    answers: dict[str, str | None] = {}
    if plan.questions:
        try:
            answers = _ask_questions([q.to_dict() for q in plan.questions])
        except (KeyboardInterrupt, EOFError):
            console.print("\n[yellow]Sorular yanıtlanmadı; LLM önerisi düşük güvenle kaydedildi.[/yellow]")
    updated = manager.apply(plan, answers)
    console.print(f"[green]{updated} işlem yeniden kategorize edildi.[/green]")
    _sync_rag(manager.repo)


def _rule_manager(repo: Repository) -> RuleManager:
    return RuleManager(repo, CategorizerAgent(repo))


@rules_app.command("duzenle")
def rules_edit(
    rule_id: int = typer.Argument(..., help="Kural ID"),
    kategori: str = typer.Option(None, "--kategori", "-k", help="Yeni kategori (numara veya ad)"),
) -> None:
    """Kuralın kategorisini değiştirir ve etkilenen işlemleri yeniden kategorize eder."""
    repo = Repository(get_settings().db_path)
    rule = repo.get_rule(rule_id)
    if rule is None:
        console.print(f"[red]Kural bulunamadı: {rule_id}[/red]")
        raise typer.Exit(code=1)
    category = _parse_category(kategori) if kategori else None
    if category is None:
        console.print(f"{rule['merchant_pattern']} → şu an: [bold]{rule['category']}[/bold]")
        _print_categories()
        while category is None:
            category = _parse_category(Prompt.ask("Yeni kategori numarası"))
    manager = _rule_manager(repo)
    _finish_plan(manager, manager.edit_rule(rule_id, category))
    repo.close()


@rules_app.command("sil")
def rules_delete(
    rule_id: int = typer.Argument(..., help="Kural ID"),
    evet: bool = typer.Option(False, "--evet", "-y", help="Onay sorma"),
) -> None:
    """Kuralı siler; etkilenen işlemler önbellek/LLM ile yeniden kategorize edilir (gerekirse sorulur)."""
    repo = Repository(get_settings().db_path)
    rule = repo.get_rule(rule_id)
    if rule is None:
        console.print(f"[red]Kural bulunamadı: {rule_id}[/red]")
        raise typer.Exit(code=1)
    count = repo.count_rule_matches(rule["merchant_pattern"])
    if not evet and not Confirm.ask(
        f"'{rule['merchant_pattern']} → {rule['category']}' silinsin mi? ({count} işlem yeniden kategorize edilecek)"
    ):
        raise typer.Exit()
    try:
        check_llm()
    except LLMUnavailableError as exc:
        console.print(f"[red]{exc}[/red] Yeniden kategorizasyon için LLM gerekli; kural silinmedi.")
        raise typer.Exit(code=1)
    manager = _rule_manager(repo)
    with console.status("Yeniden kategorize ediliyor..."):
        plan = manager.delete_rule(rule_id)
    _finish_plan(manager, plan)
    repo.close()


if __name__ == "__main__":
    app()
