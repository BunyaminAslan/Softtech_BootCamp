"""Banka şablonlarına göre deterministik ekstre parse işlemi.

Her banka bir `BankTemplate` alt sınıfıdır. Yeni banka eklemek için yeni bir sınıf
yazıp `TEMPLATES` listesine eklemek yeterlidir.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from app.models import Statement, Transaction, TxnType, add_months
from app.tools.txn_types import classify_txn_type


class ParseError(Exception):
    """Şablon metinden zorunlu bir alanı çıkaramadı."""


class UnknownBankError(Exception):
    """Metin hiçbir banka şablonuyla eşleşmedi."""


# ---------------------------------------------------------------- yardımcılar
def parse_tr_amount(text: str) -> Decimal:
    """'1.234,56' veya '-1.234,56' → Decimal."""
    try:
        return Decimal(text.strip().replace(".", "").replace(",", "."))
    except InvalidOperation as exc:
        raise ParseError(f"Tutar okunamadı: {text!r}") from exc


def parse_dot_amount(text: str) -> Decimal:
    """'1234.56' → Decimal."""
    try:
        return Decimal(text.strip().replace(",", ""))
    except InvalidOperation as exc:
        raise ParseError(f"Tutar okunamadı: {text!r}") from exc


def parse_date(text: str, fmt: str) -> date:
    try:
        return datetime.strptime(text.strip(), fmt).date()
    except ValueError as exc:
        raise ParseError(f"Tarih okunamadı: {text!r}") from exc


def find(pattern: str, text: str, field: str) -> str:
    match = re.search(pattern, text, re.MULTILINE)
    if not match:
        raise ParseError(f"Alan bulunamadı: {field}")
    return match.group(1)


def last4_from(card_text: str) -> str:
    digits = re.sub(r"\D", "", card_text)
    if len(digits) < 4:
        raise ParseError("Kart numarası okunamadı")
    return digits[-4:]


# ---------------------------------------------------------------- şablon tabanı
class BankTemplate(ABC):
    name: str
    signature: str  # metinde bu ifade geçiyorsa banka bu

    def matches(self, text: str) -> bool:
        head = "\n".join(text.splitlines()[:5])
        return self.signature in head

    @abstractmethod
    def parse_header(self, text: str) -> Statement: ...

    @abstractmethod
    def parse_line(self, line: str, statement: Statement) -> Transaction | None: ...

    def parse(self, text: str) -> tuple[Statement, list[Transaction]]:
        statement = self.parse_header(text)
        transactions = [
            txn for line in text.splitlines() if (txn := self.parse_line(line.strip(), statement))
        ]
        return statement, transactions

    @staticmethod
    def _txn(txn_date: date, desc: str, amount: Decimal,
             inst_no: str | None = None, inst_total: str | None = None) -> Transaction:
        desc = " ".join(desc.split())
        return Transaction(
            txn_date=txn_date,
            raw_description=desc,
            amount=amount,
            txn_type=classify_txn_type(desc, amount),
            installment_no=int(inst_no) if inst_no else None,
            installment_total=int(inst_total) if inst_total else None,
        )


# ---------------------------------------------------------------- bankalar
class KuzeyBankTemplate(BankTemplate):
    """GG.AA.YYYY | açıklama | taksit (3/6) | 1.234,56 (alacak eksi)."""

    name = "KuzeyBank"
    signature = "KuzeyBank"
    LINE = re.compile(
        r"^(\d{2}\.\d{2}\.\d{4})\s+(.+?)\s+(?:(\d{1,2})/(\d{1,2})\s+)?(-?[\d.]+,\d{2})$"
    )

    def parse_header(self, text: str) -> Statement:
        period = re.search(r"^Hesap Dönemi:\s*(\S+)\s*-\s*(\S+)", text, re.MULTILINE)
        if not period:
            raise ParseError("Alan bulunamadı: Hesap Dönemi")
        return Statement(
            bank=self.name,
            card_last4=last4_from(find(r"^Kart Numarası:\s*([\d *]+)", text, "Kart Numarası")),
            period_start=parse_date(period.group(1), "%d.%m.%Y"),
            period_end=parse_date(period.group(2), "%d.%m.%Y"),
            cut_off_date=parse_date(find(r"^Hesap Kesim Tarihi:\s*(\S+)", text, "Kesim"), "%d.%m.%Y"),
            due_date=parse_date(find(r"^Son Ödeme Tarihi:\s*(\S+)", text, "Son Ödeme"), "%d.%m.%Y"),
            previous_balance=parse_tr_amount(find(r"^Önceki Dönem Borcu:\s*(-?[\d.,]+)", text, "Önceki Borç")),
            total_debt=parse_tr_amount(find(r"^Dönem Borcu:\s*(-?[\d.,]+)", text, "Dönem Borcu")),
            min_payment=parse_tr_amount(find(r"^Asgari Ödeme Tutarı:\s*(-?[\d.,]+)", text, "Asgari")),
        )

    def parse_line(self, line: str, statement: Statement) -> Transaction | None:
        m = self.LINE.match(line)
        if not m:
            return None
        d, desc, no, total, amount = m.groups()
        return self._txn(parse_date(d, "%d.%m.%Y"), desc, parse_tr_amount(amount), no, total)


class LacivertBankTemplate(BankTemplate):
    """GG/AA | 1234.56 [CR] | açıklama [(2. taksit / 3)]. Yıl dönemden çıkarılır."""

    name = "Lacivert Bank"
    signature = "Lacivert Bank"
    LINE = re.compile(r"^(\d{2})/(\d{2})\s+([\d,]+\.\d{2})(\s+CR)?\s+(.+)$")
    INSTALLMENT = re.compile(r"\s*\((\d{1,2})\.\s*taksit\s*/\s*(\d{1,2})\)\s*$", re.IGNORECASE)

    def parse_header(self, text: str) -> Statement:
        period = re.search(r"^Ekstre Dönemi:\s*(\S+)\s*-\s*(\S+)", text, re.MULTILINE)
        if not period:
            raise ParseError("Alan bulunamadı: Ekstre Dönemi")
        return Statement(
            bank=self.name,
            card_last4=last4_from(find(r"^Kart No:\s*([\d *]+)", text, "Kart No")),
            period_start=parse_date(period.group(1), "%d/%m/%Y"),
            period_end=parse_date(period.group(2), "%d/%m/%Y"),
            cut_off_date=parse_date(find(r"^Ekstre Kesim:\s*(\S+)", text, "Kesim"), "%d/%m/%Y"),
            due_date=parse_date(find(r"^Son Odeme:\s*(\S+)", text, "Son Ödeme"), "%d/%m/%Y"),
            previous_balance=parse_dot_amount(find(r"^Devreden Bakiye:\s*(-?[\d.,]+)", text, "Devreden")),
            total_debt=parse_dot_amount(find(r"^Toplam Borc:\s*(-?[\d.,]+)", text, "Toplam Borç")),
            min_payment=parse_dot_amount(find(r"^Asgari Tutar:\s*(-?[\d.,]+)", text, "Asgari")),
        )

    def parse_line(self, line: str, statement: Statement) -> Transaction | None:
        m = self.LINE.match(line)
        if not m:
            return None
        day, month, amount, credit, desc = m.groups()
        # Yıl yok: dönem sonundan sonraki bir tarihse önceki yıla aittir
        year = statement.period_end.year
        txn_date = date(year, int(month), int(day))
        if txn_date > statement.period_end:
            txn_date = date(year - 1, int(month), int(day))
        value = parse_dot_amount(amount)
        if credit:
            value = -value
        no = total = None
        inst = self.INSTALLMENT.search(desc)
        if inst:
            no, total = inst.groups()
            desc = desc[: inst.start()]
        return self._txn(txn_date, desc, value, no, total)


class PusulaBankTemplate(BankTemplate):
    """açıklama | GG.AA.YYYY | taksit (2 / 4) | 1.234,56 B/A."""

    name = "Pusula Bankası"
    signature = "Pusula Bankası"
    LINE = re.compile(
        r"^(.+?)\s+(\d{2}\.\d{2}\.\d{4})\s+(?:(\d{1,2})\s*/\s*(\d{1,2})\s+)?([\d.]+,\d{2})\s+([BA])$"
    )

    def parse_header(self, text: str) -> Statement:
        return Statement(
            bank=self.name,
            card_last4=last4_from(find(r"^Kart:\s*([\d *]+)", text, "Kart")),
            period_start=parse_date(find(r"^Dönem Başlangıç:\s*(\S+)", text, "Dönem Başlangıç"), "%d.%m.%Y"),
            period_end=parse_date(find(r"^Dönem Bitiş:\s*(\S+)", text, "Dönem Bitiş"), "%d.%m.%Y"),
            cut_off_date=parse_date(find(r"^Dönem Bitiş:\s*(\S+)", text, "Kesim"), "%d.%m.%Y"),
            due_date=parse_date(find(r"^Son Ödeme Günü:\s*(\S+)", text, "Son Ödeme"), "%d.%m.%Y"),
            previous_balance=parse_tr_amount(find(r"^Geçen Dönem Bakiyesi:\s*(-?[\d.,]+)", text, "Önceki")),
            total_debt=parse_tr_amount(find(r"^Bu Dönem Toplam Borç:\s*(-?[\d.,]+)", text, "Toplam")),
            min_payment=parse_tr_amount(find(r"^Minimum Ödeme:\s*(-?[\d.,]+)", text, "Minimum")),
        )

    def parse_line(self, line: str, statement: Statement) -> Transaction | None:
        m = self.LINE.match(line)
        if not m:
            return None
        desc, d, no, total, amount, side = m.groups()
        value = parse_tr_amount(amount)
        if side == "A":
            value = -value
        return self._txn(parse_date(d, "%d.%m.%Y"), desc, value, no, total)


TR_MONTHS = {m: i for i, m in enumerate(
    ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"], 1)}
TR_DATE = r"(\d{1,2}) (" + "|".join(TR_MONTHS) + r") (\d{4})"


def parse_tr_text_date(text: str) -> date:
    """'08 Aralık 2026' → date."""
    m = re.fullmatch(TR_DATE, text.strip())
    if not m:
        raise ParseError(f"Tarih okunamadı: {text!r}")
    return date(int(m.group(3)), TR_MONTHS[m.group(2)], int(m.group(1)))


def shift_months(d: date, n: int) -> date:
    y, m = add_months(d.year, d.month, n)
    for day in (d.day, 30, 29, 28):
        try:
            return date(y, m, day)
        except ValueError:
            continue
    raise ParseError(f"Tarih kaydırılamadı: {d}")


class GarantiBBVATemplate(BankTemplate):
    """Garanti BBVA (Bonus) ekstresi.

    Satır: `GG Ay YYYY AÇIKLAMA [TAKSİTxN=TOPLAM k.Taksit] [bonus[-]] TUTAR[+]`
    - '+' sonek alacak (ödeme/iade) demektir. Bonus sütunu atılır.
    - Taksitli satırdaki tarih taksitin yansıdığı tarihtir; alışveriş tarihi = tarih − (k−1) ay
      (taksit planı her ay aynı alışveriş tarihiyle gruplanabilsin diye).
    - Satırların üstündeki banka kategori başlığı ("Süpermarket" vb.) `bank_category` olarak saklanır.
    - "EK / DEVİR KART BİLGİLERİNİZ: ... / **** 5040" sonrası işlemler o ek karta aittir.
    """

    name = "Garanti BBVA"
    signature = "Garanti BBVA"
    AMOUNT = r"[\d.]+,\d{2}"
    LINE = re.compile(
        rf"^{TR_DATE}\s+(?P<desc>.+?)"
        rf"(?:\s+(?P<inst>{AMOUNT})x(?P<n>\d{{1,2}})=(?P<total>{AMOUNT})\s+(?P<k>\d{{1,2}})\.Taksit)?"
        rf"(?:\s+{AMOUNT}-?)?\s+(?P<amount>{AMOUNT})(?P<credit>\+)?(?:\s+b+o+s+l+u+k+)*$"
    )
    EXTRA_CARD = re.compile(r"EK / DEVİR KART BİLGİLERİNİZ:.*?(\d{4})\s*$")
    # İşlemlerin üstündeki banka kategori başlığı: "Süpermarket", "Cafe & Restaurant", "Güzellik Merkezi/Kuaför"
    BANK_CATEGORY = re.compile(r"^[A-ZÇĞİÖŞÜ][a-zçğıöşü]+(?:[ &/-]+[A-ZÇĞİÖŞÜa-zçğıöşü]+){0,3}$")
    NOT_CATEGORY = {"Toplam", "Bonus", "Sayın"}

    def matches(self, text: str) -> bool:
        return "Garanti BBVA" in text and "Bonus" in text and "Hesap Kesim Tarihi" in text

    def parse_header(self, text: str) -> Statement:
        cut_off = parse_tr_text_date(find(rf"Hesap Kesim Tarihi\s+({TR_DATE})", text, "Hesap Kesim"))
        prev_cut = re.search(rf"Bir önceki hesap kesim tarihiniz\s+({TR_DATE})", text)
        start = (parse_tr_text_date(prev_cut.group(1)) if prev_cut else shift_months(cut_off, -1)) + timedelta(days=1)
        return Statement(
            bank=self.name,
            card_last4=last4_from(find(r"^Kart Numarası\s+([\d *]+)", text, "Kart Numarası")),
            period_start=start,
            period_end=cut_off,
            cut_off_date=cut_off,
            due_date=parse_tr_text_date(find(rf"Son Ödeme Tarihi:?\s+({TR_DATE})", text, "Son Ödeme")),
            previous_balance=parse_tr_amount(find(r"ÖNCEKİ DÖNEMDEN DEVİR EDİLEN TUTAR\s+([\d.,]+)", text, "Önceki")),
            total_debt=parse_tr_amount(find(r"Dönem Borcunuz\s+([\d.,]+)", text, "Dönem Borcu")),
            min_payment=parse_tr_amount(find(r"Min\. Ödeme Tutarı\s+([\d.,]+)", text, "Min. Ödeme")),
        )

    def parse(self, text: str) -> tuple[Statement, list[Transaction]]:
        statement = self.parse_header(text)
        transactions, card, bank_category, in_spending = [], None, None, False
        for line in text.splitlines():
            line = line.strip()
            if extra := self.EXTRA_CARD.search(line):
                card, bank_category = extra.group(1), None
                continue
            if "HARCAMA" in line.upper():  # yeni harcama bölümü ("... HARCAMALARINIZ") → başlık sıfırlanır
                bank_category, in_spending = None, True
                continue
            # Başlıklar yalnızca harcama bölümlerinde aranır (üst kısımdaki bonus/ilan satırları başlık değil)
            if in_spending and self.BANK_CATEGORY.match(line) and line not in self.NOT_CATEGORY and len(line) <= 40:
                bank_category = line
                continue
            if txn := self.parse_line(line, statement):
                if card:
                    txn.card_last4 = card
                txn.bank_category = bank_category
                transactions.append(txn)
        return statement, transactions

    def parse_line(self, line: str, statement: Statement) -> Transaction | None:
        m = self.LINE.match(line)
        if not m:
            return None
        txn_date = date(int(m.group(3)), TR_MONTHS[m.group(2)], int(m.group(1)))
        amount = parse_tr_amount(m["amount"])
        if m["credit"]:
            amount = -amount
        no = total = None
        if m["k"]:
            no, total = m["k"], m["n"]
            txn_date = shift_months(txn_date, -(int(no) - 1))  # yansıma tarihi → alışveriş tarihi
        return self._txn(txn_date, m["desc"], amount, no, total)


class AxessTemplate(BankTemplate):
    """Akbank Axess ekstresi (EBCDIC fontlu PDF, pdf_tools.decode_ebcdic sonrası metin).

    Satır: `GG/AA/YYYY AÇIKLAMA [(TOPLAM TL) N/k.taksit]  TUTAR[(-)] [KALAN xADET]` — tutarlar 1,234.56.
    Tarih alışveriş tarihidir. "EKSTRE BÖLDÜR" taksiti alttaki dökümden anapara (borç yapılandırma),
    faiz ve BSMV/KKDF olarak üçe ayrılır.
    """

    name = "Akbank Axess"
    signature = "Axess"
    AMOUNT = r"[\d,]+\.\d{2}"
    LINE = re.compile(
        rf"^(\d{{2}}/\d{{2}}/\d{{4}})\s+(?P<desc>.+?)"
        rf"(?:\s+\({AMOUNT} TL[^)]*\)\s+(?P<n>\d{{1,2}})/(?P<k>\d{{1,2}})\.taksit)?"
        rf"\s+(?P<amount>{AMOUNT})(?P<credit>\(-\))?(?:\s+{AMOUNT}x\d+)?\s*$"
    )
    BREAKDOWN = re.compile(
        rf"Anapara\s*:\s*({AMOUNT}) TL\s*-\s*Faiz\s*:\s*({AMOUNT}) TL\s*-\s*BSMV ve KKDF\s*:\s*({AMOUNT}) TL"
    )

    def matches(self, text: str) -> bool:
        head = "\n".join(text.splitlines()[:5])
        return "Axess" in head and "Akbank" in text

    def parse_header(self, text: str) -> Statement:
        period = re.search(r"Ekstre Dönemi\s+(\S+)-(\S+)", text)
        if not period:
            raise ParseError("Alan bulunamadı: Ekstre Dönemi")
        return Statement(
            bank=self.name,
            card_last4=last4_from(find(r"Kart (?:No:|Numaras\S)\s*([\d *]+)", text, "Kart No")),
            period_start=parse_date(period.group(1), "%d/%m/%Y"),
            period_end=parse_date(period.group(2), "%d/%m/%Y"),
            cut_off_date=parse_date(find(r"Hesap Kesim Tarihi\s+(\S+)", text, "Hesap Kesim"), "%d/%m/%Y"),
            due_date=parse_date(find(r"^Son Ödeme Tarihi\s+(\S+)", text, "Son Ödeme"), "%d/%m/%Y"),
            previous_balance=parse_dot_amount(find(r"Önceki Dönem Hesap Özeti Bakiyesi\s+([\d,.]+)", text, "Önceki")),
            total_debt=parse_dot_amount(find(r"Dönem Borcu\s+([\d,.]+)", text, "Dönem Borcu")),
            min_payment=parse_dot_amount(find(r"En Az Ödeme Tutar\S*\s+([\d,.]+)", text, "En Az Ödeme")),
        )

    def parse(self, text: str) -> tuple[Statement, list[Transaction]]:
        statement = self.parse_header(text)
        transactions: list[Transaction] = []
        for line in text.splitlines():
            line = line.strip()
            if (b := self.BREAKDOWN.search(line)) and transactions \
                    and transactions[-1].txn_type is TxnType.DEBT_RESTRUCTURE:
                transactions[-1:] = self._split_restructure(transactions[-1], *b.groups())
                continue
            if txn := self.parse_line(line, statement):
                transactions.append(txn)
        return statement, transactions

    def _split_restructure(self, txn: Transaction, principal: str, interest: str, tax: str) -> list[Transaction]:
        p, i, t = (parse_dot_amount(x) for x in (principal, interest, tax))
        if p + i + t != txn.amount:
            raise ParseError(f"Yapılandırma dökümü tutmuyor: {p}+{i}+{t} != {txn.amount}")
        base = txn.raw_description
        # Faiz/vergi bu taksitin ayına aittir (alışveriş ayı + k−1), anapara taksit kuralıyla zaten oraya düşer
        posted = shift_months(txn.txn_date, (txn.installment_no or 1) - 1)
        return [
            txn.model_copy(update={"amount": p}),
            Transaction(txn_date=posted, raw_description=f"{base} FAİZ", amount=i, txn_type=TxnType.INTEREST),
            Transaction(txn_date=posted, raw_description=f"{base} BSMV ve KKDF", amount=t, txn_type=TxnType.FEE),
        ]

    def parse_line(self, line: str, statement: Statement) -> Transaction | None:
        m = self.LINE.match(line)
        if not m:
            return None
        amount = parse_dot_amount(m["amount"])
        if m["credit"]:
            amount = -amount
        return self._txn(parse_date(m.group(1), "%d/%m/%Y"), m["desc"], amount, m["k"], m["n"])


TEMPLATES: list[BankTemplate] = [
    KuzeyBankTemplate(), LacivertBankTemplate(), PusulaBankTemplate(), GarantiBBVATemplate(), AxessTemplate(),
]


def detect_bank(text: str) -> BankTemplate | None:
    """FR-02: metne uyan banka şablonunu döner; tanınmazsa None."""
    return next((t for t in TEMPLATES if t.matches(text)), None)


def parse_with_template(text: str, template: BankTemplate | None = None) -> tuple[Statement, list[Transaction]]:
    template = template or detect_bank(text)
    if template is None:
        raise UnknownBankError("Banka formatı tanınmadı")
    return template.parse(text)
