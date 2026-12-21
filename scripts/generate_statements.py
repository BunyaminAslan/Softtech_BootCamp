"""Sentetik kredi kartı ekstreleri üretir (doc.md §12.1).

3 hayali banka, her biri farklı PDF formatında, Ağustos–Kasım 2026 dönemleri (4 ay).
Her işlemin doğru tipi/kategorisi `data/samples/ground_truth.json` dosyasına yazılır.

Kasıtlı olarak içerilenler:
- Ödeme satırı ve iade (iade bir sonraki ekstrede)
- Taksitli işlemler; biri dönem öncesi tarihli (TODO T-01)
- Aynı aboneliğin (NETFLIX) iki farklı karttan çekilmesi
- Yıllık kart ücreti, gecikme faizi + BSMV/KKDF, nakit avans + ücreti
- Anormal yüksek tutar (yeni merchant) ve aynı gün mükerrer işlem
- Belirsiz merchant'lar (HEPSIPAY*, IYZICO*, PAYTR*)

Kullanım:  python scripts/generate_statements.py [--out data/samples]
Tüm veriler hayalidir; kişi, kart no, TCKN, IBAN uydurmadır.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from fpdf import FPDF

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.models import Category, TxnType  # noqa: E402

SEED = 42
STATEMENT_MONTHS = [(2026, 8), (2026, 9), (2026, 10), (2026, 11)]  # 4 ay: abonelik kuralı ≥4 ay ister

# Hayali kişisel bilgiler (PII maskeleme testleri için PDF'e basılır)
HOLDER = "AYŞE YILMAZ"
TCKN = "10000000146"
ADDRESS = "Moda Cad. No:12 D:3 Kadıköy/İstanbul"
PHONE = "0532 000 00 00"

C = Category
T = TxnType


# ---------------------------------------------------------------- veri yapıları
@dataclass
class Txn:
    txn_date: date
    raw_description: str
    amount: Decimal  # işaretli: alacak negatif
    txn_type: TxnType
    category: Category | None
    merchant: str | None
    installment_no: int | None = None
    installment_total: int | None = None
    ambiguous: bool = False
    subscription: str | None = None  # abonelik grubu adı
    anomaly: str | None = None  # high_amount | duplicate


@dataclass
class Card:
    bank: str
    card_number: str
    cut_off_day: int
    first_previous_balance: Decimal
    payment_ratio: Decimal  # önceki borcun ne kadarı ödenir
    events: list[Txn] = field(default_factory=list)
    installment_plans: list[dict] = field(default_factory=list)

    @property
    def last4(self) -> str:
        return self.card_number[-4:]


@dataclass
class StatementData:
    card: Card
    period_start: date
    period_end: date
    due_date: date
    previous_balance: Decimal
    transactions: list[Txn]

    @property
    def total_debt(self) -> Decimal:
        return self.previous_balance + sum((t.amount for t in self.transactions), Decimal("0"))

    @property
    def min_payment(self) -> Decimal:
        return max(self.total_debt * Decimal("0.20"), Decimal("0")).quantize(
            Decimal("0.01"), ROUND_HALF_UP
        )


def D(value: str | float) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), ROUND_HALF_UP)


# ---------------------------------------------------------------- dolgu işlemleri
FILLER: dict[Category, list[tuple[str, str, float, float]]] = {
    # kategori: [(ham açıklama, normalize merchant, min, max)]
    C.GROCERY: [
        ("MIGROS TICARET A.S.", "Migros", 180, 1450),
        ("A101 YENI MAGAZACILIK", "A101", 90, 650),
        ("BIM BIRLESIK MAGAZALAR", "BIM", 80, 540),
        ("CARREFOURSA ATASEHIR", "CarrefourSA", 220, 1380),
    ],
    C.FOOD: [
        ("YS*YEMEKSEPETI IST 34", "Yemeksepeti", 160, 480),
        ("GETIR YEMEK", "Getir Yemek", 150, 420),
        ("STARBUCKS KADIKOY", "Starbucks", 95, 260),
        ("BURGER KING 0042", "Burger King", 140, 330),
    ],
    C.TRANSPORT: [
        ("SHELL PETROL ISTANBUL", "Shell", 900, 2100),
        ("OPET AKARYAKIT 1123", "Opet", 850, 1950),
        ("ISTANBULKART DOLUM", "İstanbulkart", 100, 400),
        ("BITAKSI", "BiTaksi", 120, 390),
    ],
    C.CLOTHING: [
        ("HEPSIPAY*TRENDYOL", "Trendyol", 250, 900),
        ("LC WAIKIKI 0218", "LC Waikiki", 300, 1100),
    ],
    C.HEALTH: [("ECZANE SIFA", "Şifa Eczanesi", 80, 450)],
    C.PERSONAL_CARE: [("GRATIS KADIKOY", "Gratis", 120, 520), ("WATSONS 044", "Watsons", 110, 480)],
    C.ENTERTAINMENT: [("CINEMAXIMUM", "Cinemaximum", 220, 480), ("STEAM PURCHASE", "Steam", 150, 650)],
    C.HOME: [("KOCTAS ATASEHIR", "Koçtaş", 300, 1400)],
}
# Her dönemde kategori başına kaç dolgu işlemi
FILLER_COUNTS = {
    C.GROCERY: 5, C.FOOD: 4, C.TRANSPORT: 3, C.CLOTHING: 1,
    C.HEALTH: 1, C.PERSONAL_CARE: 1, C.ENTERTAINMENT: 1, C.HOME: 1,
}


# ---------------------------------------------------------------- kartlar ve olaylar
def build_cards() -> list[Card]:
    kuzey = Card("KuzeyBank", "5555444433331234", 15, D("8420.50"), Decimal("1"))
    lacivert = Card("Lacivert Bank", "4444333322225678", 20, D("5310.75"), Decimal("1"))
    pusula = Card("Pusula Bankası", "6666555544449012", 28, D("6000.00"), Decimal("0.5"))

    def add(card: Card, d: date, desc: str, amount: str, ttype: TxnType,
            cat: Category | None, merchant: str | None, **kw) -> None:
        card.events.append(Txn(d, desc, D(amount), ttype, cat, merchant, **kw))

    # --- Abonelikler (aylık, düzenli)
    for month in (8, 9, 10, 11):
        add(kuzey, date(2026, month, 5), "NETFLIX.COM", "229.99", T.SPEND, C.SUBSCRIPTION,
            "Netflix", subscription="Netflix")
        add(kuzey, date(2026, month, 12), "SPOTIFY P1A2B3", "59.99", T.SPEND, C.SUBSCRIPTION,
            "Spotify", subscription="Spotify")
        add(lacivert, date(2026, month, 8), "NETFLIX.COM", "229.99", T.SPEND, C.SUBSCRIPTION,
            "Netflix", subscription="Netflix")  # mükerrer abonelik
        add(lacivert, date(2026, month, 1), "MACFIT SPOR MERKEZI", "1250.00", T.SPEND,
            C.ENTERTAINMENT, "MACFit", subscription="MACFit")
        add(pusula, date(2026, month, 3), "DISNEY PLUS", "164.90", T.SPEND, C.SUBSCRIPTION,
            "Disney+", subscription="Disney+")

    # --- Faturalar (aylık, tutar değişken)
    for month, amount in ((8, "425.60"), (9, "412.30"), (10, "455.10"), (11, "438.75")):
        add(kuzey, date(2026, month, 2), "TURKCELL FATURA", amount, T.SPEND, C.BILLS, "Turkcell",
            subscription="Turkcell")  # faturalar da abonelik sayılır (karar); Enerjisa ±%10 dışında
    for month, amount in ((8, "1410.30"), (9, "1180.40"), (10, "965.20"), (11, "1320.60")):
        add(lacivert, date(2026, month, 14), "ENERJISA ELEKTRIK", amount, T.SPEND, C.BILLS, "Enerjisa")

    # --- Ödemeler (önceki dönemin son ödeme tarihinde) — tutarlar sonra hesaplanır
    # --- İade: Eylül alışverişi, Ekim'de iade (farklı ekstre)
    add(kuzey, date(2026, 9, 20), "HEPSIPAY*TRENDYOL", "899.90", T.SPEND, C.CLOTHING, "Trendyol")
    add(kuzey, date(2026, 10, 20), "IADE HEPSIPAY*TRENDYOL", "-899.90", T.REFUND, C.CLOTHING, "Trendyol")
    add(pusula, date(2026, 11, 2), "LC WAIKIKI 0218", "649.99", T.SPEND, C.CLOTHING, "LC Waikiki")
    add(pusula, date(2026, 11, 9), "IADE LC WAIKIKI 0218", "-649.99", T.REFUND, C.CLOTHING, "LC Waikiki")

    # --- Kart maliyetleri
    add(kuzey, date(2026, 11, 15), "YILLIK KART UCRETI", "1250.00", T.FEE, C.CARD_COSTS, None)
    add(pusula, date(2026, 10, 28), "GECIKME FAIZI", "187.45", T.INTEREST, C.CARD_COSTS, None)
    add(pusula, date(2026, 10, 28), "BSMV", "28.12", T.FEE, C.CARD_COSTS, None)
    add(pusula, date(2026, 10, 28), "KKDF", "28.12", T.FEE, C.CARD_COSTS, None)
    add(lacivert, date(2026, 9, 10), "NAKIT AVANS ATM", "2000.00", T.CASH_ADVANCE, None, None)
    add(lacivert, date(2026, 9, 10), "NAKIT AVANS UCRETI", "45.00", T.FEE, C.CARD_COSTS, None)

    # --- Anomaliler
    add(lacivert, date(2026, 11, 8), "LUXE STEAKHOUSE NISANTASI", "7850.00", T.SPEND, C.FOOD,
        "Luxe Steakhouse", anomaly="high_amount")
    for _ in range(2):
        add(pusula, date(2026, 11, 12), "YS*YEMEKSEPETI IST 34", "312.50", T.SPEND, C.FOOD,
            "Yemeksepeti", anomaly="duplicate")

    # --- Belirsiz merchant'lar (kullanıcıya sorulmalı)
    add(kuzey, date(2026, 9, 28), "PAYTR*KMN LTD STI", "475.00", T.SPEND, C.HOME, "KMN Ltd",
        ambiguous=True)
    add(lacivert, date(2026, 10, 3), "IYZICO*ABC TICARET", "1340.00", T.SPEND, C.ELECTRONICS,
        "ABC Ticaret", ambiguous=True)
    add(pusula, date(2026, 11, 21), "HEPSIPAY*XYZ MAGAZA", "850.00", T.SPEND, C.CLOTHING,
        "XYZ Mağaza", ambiguous=True)

    # --- Tek seferlik
    add(kuzey, date(2026, 10, 7), "UDEMY.COM", "349.99", T.SPEND, C.EDUCATION, "Udemy")
    add(pusula, date(2026, 10, 15), "PEGASUS HAVA YOLLARI", "2340.00", T.SPEND, C.TRAVEL, "Pegasus")

    # --- Taksit planları: (alışveriş tarihi, açıklama, merchant, kategori, toplam, taksit sayısı)
    kuzey.installment_plans.append(dict(  # T-01: dönem öncesi tarihli taksit (Temmuz)
        purchase=date(2026, 7, 10), desc="MEDIAMARKT ATASEHIR", merchant="MediaMarkt",
        category=C.ELECTRONICS, total=D("15000.00"), n=6))
    lacivert.installment_plans.append(dict(
        purchase=date(2026, 9, 25), desc="IKEA BAYRAMPASA", merchant="IKEA",
        category=C.HOME, total=D("4500.00"), n=3))
    pusula.installment_plans.append(dict(
        purchase=date(2026, 10, 2), desc="TEKNOSA KADIKOY", merchant="Teknosa",
        category=C.ELECTRONICS, total=D("10000.00"), n=4))

    return [kuzey, lacivert, pusula]


def periods(card: Card) -> list[tuple[date, date, date]]:
    """[(dönem başı, dönem sonu/kesim, son ödeme)] listesi."""
    result = []
    for year, month in STATEMENT_MONTHS:
        end = date(year, month, card.cut_off_day)
        prev_month = (end.replace(day=1) - timedelta(days=1)).replace(day=card.cut_off_day)
        start = prev_month + timedelta(days=1)
        result.append((start, end, end + timedelta(days=10)))
    return result


def build_statements(cards: list[Card], rng: random.Random) -> list[StatementData]:
    statements: list[StatementData] = []
    for card in cards:
        all_periods = periods(card)
        for e in card.events:
            if not any(s <= e.txn_date <= en for s, en, _ in all_periods):
                raise ValueError(f"{card.bank}: {e.txn_date} {e.raw_description} hiçbir döneme düşmüyor")
        previous_balance = card.first_previous_balance
        previous_due = None
        # İlk dönemin ödemesi: dönem başından ~9 gün sonra
        for idx, (start, end, due) in enumerate(periods(card)):
            txns = [e for e in card.events if start <= e.txn_date <= end]

            # Ödeme satırı
            pay_date = previous_due if previous_due else start + timedelta(days=9)
            pay_amount = (previous_balance * card.payment_ratio).quantize(Decimal("0.01"), ROUND_HALF_UP)
            txns.append(Txn(pay_date, "ODEME - TESEKKUR EDERIZ", -pay_amount, T.PAYMENT, None, None))

            # Taksitler: alışverişin ilk taksiti, alışverişin düştüğü ekstrede
            for plan in card.installment_plans:
                first_idx = _statement_index_for(card, plan["purchase"])
                k = idx - first_idx + 1
                if 1 <= k <= plan["n"]:
                    txns.append(Txn(
                        plan["purchase"], plan["desc"], (plan["total"] / plan["n"]).quantize(Decimal("0.01")),
                        T.SPEND, plan["category"], plan["merchant"],
                        installment_no=k, installment_total=plan["n"],
                    ))

            # Dolgu işlemleri
            for category, count in FILLER_COUNTS.items():
                for _ in range(count):
                    desc, merchant, lo, hi = rng.choice(FILLER[category])
                    day = start + timedelta(days=rng.randint(0, (end - start).days))
                    amount = D(rng.uniform(lo, hi))
                    txns.append(Txn(day, desc, amount, T.SPEND, category, merchant))

            txns.sort(key=lambda t: (t.txn_date, t.raw_description))
            st = StatementData(card, start, end, due, previous_balance, txns)
            statements.append(st)
            previous_balance = st.total_debt
            previous_due = due
    return statements


def _statement_index_for(card: Card, d: date) -> int:
    """Tarihin düştüğü ekstrenin STATEMENT_MONTHS içindeki indeksi (öncesi negatif)."""
    year, month = d.year, d.month
    if d.day > card.cut_off_day:  # kesimden sonra → bir sonraki ayın ekstresi
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    first_year, first_month = STATEMENT_MONTHS[0]
    return (year * 12 + month) - (first_year * 12 + first_month)


# ---------------------------------------------------------------- muhasebe ayı (T-01)
def expected_accounting_month(t: Txn, period_end: date) -> str:
    """BR-04 kararı: ekstredeki her işlem ekstrenin (hesap kesim tarihinin) ayına yazılır."""
    return f"{period_end:%Y-%m}"


# ---------------------------------------------------------------- PDF çıktısı
def tr_amount(value: Decimal) -> str:
    """1.234,56 biçimi."""
    s = f"{abs(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"-{s}" if value < 0 else s


def font_path() -> Path:
    candidates = [
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/Library/Fonts/Arial.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    ]
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError("Türkçe karakter destekli bir TTF font bulunamadı (Arial / DejaVuSans).")


class StatementPDF(FPDF):
    def __init__(self) -> None:
        super().__init__()
        regular = font_path()
        bold = next((b for b in (regular.with_name("arialbd.ttf"), regular.with_name("DejaVuSans-Bold.ttf"),
                                 regular.with_name("Arial Bold.ttf")) if b.exists()), regular)
        self.add_font("Main", "", str(regular))
        self.add_font("Main", "B", str(bold))
        self.set_auto_page_break(auto=True, margin=15)
        self.add_page()
        self.set_font("Main", size=10)

    def line_text(self, text: str, size: int = 10, h: float = 6) -> None:
        self.set_font("Main", size=size)
        self.cell(0, h, text, new_x="LMARGIN", new_y="NEXT")


def fmt_card_number(n: str) -> str:
    return " ".join(n[i:i + 4] for i in range(0, 16, 4))


def render_kuzey(st: StatementData, path: Path) -> None:
    """KuzeyBank: GG.AA.YYYY, 1.234,56, ayrı taksit sütunu (3/6), alacak eksi işaretli."""
    pdf = StatementPDF()
    pdf.line_text("KuzeyBank", size=18, h=10)
    pdf.line_text("Kredi Kartı Hesap Özeti", size=12)
    pdf.ln(2)
    for line in (
        f"Kart Sahibi: {HOLDER}",
        f"T.C. Kimlik No: {TCKN}",
        f"Adres: {ADDRESS}",
        f"Kart Numarası: {fmt_card_number(st.card.card_number)}",
        f"Hesap Dönemi: {st.period_start:%d.%m.%Y} - {st.period_end:%d.%m.%Y}",
        f"Hesap Kesim Tarihi: {st.period_end:%d.%m.%Y}",
        f"Son Ödeme Tarihi: {st.due_date:%d.%m.%Y}",
        f"Önceki Dönem Borcu: {tr_amount(st.previous_balance)} TL",
        f"Dönem Borcu: {tr_amount(st.total_debt)} TL",
        f"Asgari Ödeme Tutarı: {tr_amount(st.min_payment)} TL",
    ):
        pdf.line_text(line)
    pdf.ln(4)
    with pdf.table(col_widths=(28, 102, 20, 40), text_align=("LEFT", "LEFT", "CENTER", "RIGHT")) as table:
        table.row(["İşlem Tarihi", "Açıklama", "Taksit", "Tutar (TL)"])
        for t in st.transactions:
            taksit = f"{t.installment_no}/{t.installment_total}" if t.installment_no else ""
            table.row([f"{t.txn_date:%d.%m.%Y}", t.raw_description, taksit, tr_amount(t.amount)])
    pdf.ln(4)
    pdf.line_text("Ödeme için IBAN: TR00 0001 2345 6789 0123 4567 89", size=8)
    pdf.output(str(path))


def render_lacivert(st: StatementData, path: Path) -> None:
    """Lacivert Bank: GG/AA, 1234.56, alacak 'CR' ekli, taksit açıklamada '(2. taksit / 3)'."""
    pdf = StatementPDF()
    pdf.line_text("Lacivert Bank", size=18, h=10)
    pdf.line_text("KREDI KARTI EKSTRESI", size=12)
    pdf.ln(2)
    for line in (
        f"Sayın {HOLDER}",
        f"{ADDRESS} Tel: {PHONE}",
        f"Kart No: {fmt_card_number(st.card.card_number)}",
        f"Ekstre Dönemi: {st.period_start:%d/%m/%Y} - {st.period_end:%d/%m/%Y}",
        f"Ekstre Kesim: {st.period_end:%d/%m/%Y}",
        f"Son Odeme: {st.due_date:%d/%m/%Y}",
        f"Devreden Bakiye: {st.previous_balance:.2f}",
        f"Toplam Borc: {st.total_debt:.2f}",
        f"Asgari Tutar: {st.min_payment:.2f}",
    ):
        pdf.line_text(line)
    pdf.ln(4)
    pdf.line_text("Tarih    Tutar    Açıklama", size=10)
    for t in st.transactions:
        amount = f"{abs(t.amount):.2f} CR" if t.amount < 0 else f"{t.amount:.2f}"
        desc = t.raw_description
        if t.installment_no:
            desc += f" ({t.installment_no}. taksit / {t.installment_total})"
        pdf.line_text(f"{t.txn_date:%d/%m}    {amount}    {desc}", size=9, h=5)
    pdf.output(str(path))


def render_pusula(st: StatementData, path: Path) -> None:
    """Pusula Bankası: açıklama önce, GG.AA.YYYY, '1.234,56 B/A' (Borç/Alacak), taksit '2 / 4'."""
    pdf = StatementPDF()
    pdf.line_text("Pusula Bankası", size=18, h=10)
    pdf.line_text("Kredi Kartı Ekstresi", size=12)
    pdf.ln(2)
    for line in (
        f"Müşteri: {HOLDER}  TCKN: {TCKN}",
        f"Kart: {fmt_card_number(st.card.card_number)}",
        f"Dönem Başlangıç: {st.period_start:%d.%m.%Y}",
        f"Dönem Bitiş: {st.period_end:%d.%m.%Y}",
        f"Son Ödeme Günü: {st.due_date:%d.%m.%Y}",
        f"Geçen Dönem Bakiyesi: {tr_amount(st.previous_balance)} TL",
        f"Bu Dönem Toplam Borç: {tr_amount(st.total_debt)} TL",
        f"Minimum Ödeme: {tr_amount(st.min_payment)} TL",
    ):
        pdf.line_text(line)
    pdf.ln(4)
    with pdf.table(col_widths=(95, 30, 20, 45), text_align=("LEFT", "CENTER", "CENTER", "RIGHT")) as table:
        table.row(["Açıklama", "İşlem Tarihi", "Taksit", "Tutar"])
        for t in st.transactions:
            taksit = f"{t.installment_no} / {t.installment_total}" if t.installment_no else ""
            amount = f"{tr_amount(abs(t.amount))} {'A' if t.amount < 0 else 'B'}"
            table.row([t.raw_description, f"{t.txn_date:%d.%m.%Y}", taksit, amount])
    pdf.ln(4)
    pdf.line_text("B: Borç  A: Alacak", size=8)
    pdf.output(str(path))


RENDERERS = {"KuzeyBank": render_kuzey, "Lacivert Bank": render_lacivert, "Pusula Bankası": render_pusula}
FILE_PREFIX = {"KuzeyBank": "kuzeybank", "Lacivert Bank": "lacivert", "Pusula Bankası": "pusula"}


# ---------------------------------------------------------------- ground truth
def statement_truth(st: StatementData, file: str) -> dict:
    return {
        "file": file,
        "bank": st.card.bank,
        "card_last4": st.card.last4,
        "period_start": st.period_start.isoformat(),
        "period_end": st.period_end.isoformat(),
        "due_date": st.due_date.isoformat(),
        "previous_balance": str(st.previous_balance),
        "total_debt": str(st.total_debt),
        "min_payment": str(st.min_payment),
        "transactions": [
            {
                "txn_date": t.txn_date.isoformat(),
                "raw_description": t.raw_description,
                "amount": str(t.amount),
                "txn_type": t.txn_type.value,
                "category": t.category.value if t.category else None,
                "merchant": t.merchant,
                "installment_no": t.installment_no,
                "installment_total": t.installment_total,
                "accounting_month": expected_accounting_month(t, st.period_end),
                "ambiguous": t.ambiguous,
                "subscription": t.subscription,
                "anomaly": t.anomaly,
            }
            for t in st.transactions
        ],
    }


def ground_truth(statements: list[StatementData], files: list[str]) -> dict:
    data: dict = {"statements": [statement_truth(st, f) for st, f in zip(statements, files)]}
    data["expected"] = {
        "subscriptions": ["Netflix", "Spotify", "MACFit", "Disney+", "Turkcell"],  # faturalar dahil (karar)
        "duplicate_subscriptions": [{"merchant": "Netflix", "cards": ["1234", "5678"]}],
        "anomalies": [
            {"type": "high_amount", "merchant": "Luxe Steakhouse", "date": "2026-11-08", "amount": "7850.00"},
            {"type": "duplicate", "merchant": "Yemeksepeti", "date": "2026-11-12", "amount": "312.50"},
        ],
        # Kasım ekstrelerinden sonra kalan taksitler, gelecek ekstre ayına göre (BR-04: ekstre ayı)
        # MediaMarkt 5/6 Kasım ekstresinde → 6/6 Aralık; IKEA (25 Eyl, kesim 20) 1/3 Ekim, 2/3 Kasım → 3/3 Aralık;
        # Teknosa 1/4 Ekim, 2/4 Kasım → 3/4 Aralık, 4/4 Ocak
        "remaining_installments": {
            "2026-12": str(D("2500.00") + D("1500.00") + D("2500.00")),
            "2027-01": str(D("2500.00")),
        },
    }
    return data


# ---------------------------------------------------------------- tanınmayan banka (LLM ile çıkarma testi)
TR_MONTHS = ["Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"]
UNKNOWN_DIR = "unknown"


def build_unknown_statement() -> StatementData:
    """Şablonu olmayan 'Yıldız Finans' formatında tek ekstre (doc §12.3: tanınmayan banka)."""
    card = Card("Yıldız Finans", "3333222211113456", 10, D("2150.00"), Decimal("1"))
    rows = [
        (date(2026, 10, 14), "MIGROS TICARET A.S.", "642.18", T.SPEND, C.GROCERY, "Migros"),
        (date(2026, 10, 18), "STARBUCKS KADIKOY", "187.50", T.SPEND, C.FOOD, "Starbucks"),
        (date(2026, 10, 20), "ODEME - TESEKKUR EDERIZ", "-2150.00", T.PAYMENT, None, None),
        (date(2026, 10, 25), "OPET AKARYAKIT 1123", "1450.75", T.SPEND, C.TRANSPORT, "Opet"),
        (date(2026, 10, 29), "ECZANE SIFA", "238.40", T.SPEND, C.HEALTH, "Şifa Eczanesi"),
        (date(2026, 11, 2), "LC WAIKIKI 0218", "899.99", T.SPEND, C.CLOTHING, "LC Waikiki"),
        (date(2026, 11, 5), "IADE LC WAIKIKI 0218", "-899.99", T.REFUND, C.CLOTHING, "LC Waikiki"),
        (date(2026, 11, 7), "BITAKSI", "214.30", T.SPEND, C.TRANSPORT, "BiTaksi"),
    ]
    txns = [Txn(d, desc, D(a), tt, cat, m) for d, desc, a, tt, cat, m in rows]
    return StatementData(card, date(2026, 10, 11), date(2026, 11, 10), date(2026, 11, 20),
                         card.first_previous_balance, txns)


def render_unknown(st: StatementData, path: Path) -> None:
    """Yıldız Finans: ay adlı tarih, 'TL 1.234,56', alacak '(alacak)' ekli, '·' ayraçlı satırlar."""
    def tr_date(d: date) -> str:
        return f"{d.day:02d} {TR_MONTHS[d.month - 1]} {d.year}"

    pdf = StatementPDF()
    pdf.line_text("YILDIZ FİNANS", size=18, h=10)
    pdf.line_text("Kart Hesap Bildirimi", size=12)
    pdf.ln(2)
    for line in (
        f"Hesap sahibi {HOLDER}",
        f"Kart {fmt_card_number(st.card.card_number)}",
        f"Bildirim dönemi {tr_date(st.period_start)} – {tr_date(st.period_end)}",
        f"Kesim günü {st.period_end:%d.%m.%Y} / Ödeme son gün {st.due_date:%d.%m.%Y}",
        f"Önceki bakiye TL {tr_amount(st.previous_balance)}",
        f"Güncel borç TL {tr_amount(st.total_debt)}",
        f"En az ödenecek TL {tr_amount(st.min_payment)}",
    ):
        pdf.line_text(line)
    pdf.ln(4)
    for t in st.transactions:
        amount = f"TL {tr_amount(abs(t.amount))}" + (" (alacak)" if t.amount < 0 else "")
        pdf.line_text(f"{tr_date(t.txn_date)} · {t.raw_description} · {amount}", size=9, h=5)
    pdf.output(str(path))


def generate(out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(SEED)
    statements = build_statements(build_cards(), rng)
    paths, files = [], []
    for st in statements:
        name = f"{FILE_PREFIX[st.card.bank]}_{st.period_end:%Y-%m}.pdf"
        path = out_dir / name
        RENDERERS[st.card.bank](st, path)
        paths.append(path)
        files.append(name)
    gt = ground_truth(statements, files)

    # Tanınmayan banka örneği ayrı klasörde: ana veri setini (analiz beklentilerini) etkilemez
    unknown = build_unknown_statement()
    (out_dir / UNKNOWN_DIR).mkdir(exist_ok=True)
    unknown_name = f"{UNKNOWN_DIR}/yildiz_{unknown.period_end:%Y-%m}.pdf"
    render_unknown(unknown, out_dir / unknown_name)
    gt["unknown_statements"] = [statement_truth(unknown, unknown_name)]
    paths.append(out_dir / unknown_name)

    (out_dir / "ground_truth.json").write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding="utf-8")
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "samples")
    args = parser.parse_args()
    paths = generate(args.out)
    for p in paths:
        print(f"oluşturuldu: {p}")
    print(f"ground truth: {args.out / 'ground_truth.json'}")


if __name__ == "__main__":
    main()
