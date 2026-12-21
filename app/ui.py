"""Terminal çıktısı yardımcıları: yazma (daktilo) efekti.

Efekt yalnızca GÖSTERİMDİR: metin önce tamamen üretilir ve doğrulanır (post-check), sonra harf harf
yazdırılır — doğrulanmamış bir taslak ekrana hiç düşmez. Gerçek terminal değilse (yönlendirme, test,
CI) veya `TYPEWRITER_EFFECT=false` ise metin normal basılır. Ctrl+C kalan metni anında basar.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext

from rich.console import Console, RenderableType
from rich.markup import escape

CHARS_PER_SECOND = 220      # kısa cevaplar için okuma hızına yakın
MAX_SECONDS = 3.0           # uzun metinler (rapor) bu sürede biter: hız otomatik artar
TICK = 0.012                # bundan kısa beklemeler yerine birkaç harf birlikte yazılır


def typewrite(console: Console, renderable: RenderableType, *, enabled: bool = True,
              cps: float = CHARS_PER_SECOND, max_seconds: float = MAX_SECONDS,
              sleep: Callable[[float], None] = time.sleep) -> None:
    if not enabled or not console.is_terminal or console.legacy_windows:
        console.print(renderable)
        return

    lines = console.render_lines(renderable, console.options, pad=False, new_lines=True)
    segments = [seg for line in lines for seg in line if not seg.control]
    visible = sum(len(seg.text.strip()) for seg in segments) or 1
    per_char = min(1 / cps, max_seconds / visible)
    chunk = max(1, round(TICK / per_char)) if per_char < TICK else 1
    color_system = getattr(console, "_color_system", None)
    out = console.file

    def emit(text: str, style) -> None:
        out.write(style.render(text, color_system=color_system) if style and color_system else text)

    seg_index, pos, written = 0, 0, 0  # Ctrl+C gelirse kalan metin (seg_index, pos)'tan efektsiz basılır
    try:
        for seg_index, seg in enumerate(segments):
            pos = 0
            while pos < len(seg.text):
                piece = seg.text[pos:pos + max(1, chunk - written)]
                emit(piece, seg.style)
                pos += len(piece)
                written += len(piece.strip())
                if written >= chunk:  # birikmiş görünür harf sayısı kadar bekle (toplam süre sınırı korunur)
                    out.flush()
                    sleep(per_char * written)
                    written = 0
    except KeyboardInterrupt:
        seg = segments[seg_index]
        emit(seg.text[pos:], seg.style)
        for rest in segments[seg_index + 1:]:
            emit(rest.text, rest.style)
    out.flush()


def enable_windows_ansi() -> None:
    """Windows konsolunda ANSI (VT) işlemeyi açar; böylece Rich renkleri ANSI ile yazar ve yazma efekti
    eski (legacy) konsolda da çalışır. Windows dışında veya başarısız olursa sessizce hiçbir şey yapmaz."""
    import sys

    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass


STEP_ICONS = {"Supervisor": "🧭", "Analist": "📊", "Arama": "🔎", "Danışman": "💡"}
STEP_MAX_CHARS = 400


@contextmanager
def agent_steps(console: Console, enabled: bool = True) -> Iterator[None]:
    """Bu blok süresince agent'ların iz akışını (app.trace) soluk renkte, geldiği anda basar."""
    if not enabled:
        with nullcontext():
            yield
        return
    from app import trace

    def show(source: str, text: str) -> None:
        text = " ".join(text.split())
        if len(text) > STEP_MAX_CHARS:
            text = text[:STEP_MAX_CHARS - 1] + "…"
        console.print(f"[grey50]  {STEP_ICONS.get(source, '•')} {escape(source)}: {escape(text)}[/grey50]",
                      highlight=False)

    with trace.listening(show):
        yield
