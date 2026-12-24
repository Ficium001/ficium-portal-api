"""The proposal report as a PDF: core/deal_report.py says what it holds, this only lays it out.

Set in the portal's own typeface (app/assets/fonts, SIL Open Font License). The built-in PDF fonts
know Western European letters only, and a client's name must never come out as black squares.
"""

from __future__ import annotations

import io
from functools import cache, partial
from pathlib import Path
from threading import Lock
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib.colors import Color, HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    CondPageBreak,
    Flowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
)

from .deal_report import Report, Section, Standing, day

FONTS = Path(__file__).resolve().parents[1] / "assets" / "fonts"
INK, MUTED, LINE = (HexColor(c) for c in ("#14162b", "#5b6078", "#e6e7ee"))
# The bar: finished stages quieter than the one it is at.
FINISHED, TO_COME = HexColor("#9b9cf0"), HexColor("#d5d7e2")
# Behind the first box, and its text: under way, waiting, late, finished, stopped.
TONES = {
    "going": ("#eeeefc", "#2829b4"),
    "waiting": ("#fff7e6", "#8a5300"),
    "late": ("#fdecec", "#a11212"),
    "done": ("#eaf7ef", "#14663a"),
    "stopped": ("#f1f1f5", "#14162b"),
}
MARGIN = 18 * mm
# reportlab shares each typeface, and its place in the font file, between all reports: made at the
# same moment, they failed or got each other's letters.
_ONE_AT_A_TIME = Lock()
WIDTH = A4[0] - 2 * MARGIN


@cache
def _styles() -> dict[str, ParagraphStyle]:
    pdfmetrics.registerFont(TTFont("Body", str(FONTS / "InterTight-Regular.ttf")))
    pdfmetrics.registerFont(TTFont("Strong", str(FONTS / "InterTight-SemiBold.ttf")))

    def style(
        name: str, size: float, font: str = "Body", color: Color = INK, **more: Any
    ) -> ParagraphStyle:
        return ParagraphStyle(
            name, fontName=font, fontSize=size, leading=size * 1.38, textColor=color, **more
        )

    return {
        "client": style("client", 20, "Strong"),
        "subtitle": style("subtitle", 10.5, color=MUTED),
        "headline": style("headline", 12.5, "Strong"),
        "title": style("title", 12, "Strong", spaceAfter=2 * mm),
        "note": style("note", 9.5, color=MUTED, spaceAfter=1.5 * mm),
        "body": style("body", 9.5),
        "strong": style("strong", 9.5, "Strong"),
        "label": style("label", 9, color=MUTED),
        "foot": style("foot", 8, color=MUTED),
    }


def _p(words: str | list[str], style: str = "body") -> Paragraph:
    """Text from the record, never markup. Lines after the first are a quieter note on it,
    unless they are a list: then all are alike."""
    if isinstance(words, list):
        return Paragraph("<br/>".join(escape(w) for w in words), _styles()[style])
    first, *rest = escape(words).split("\n")
    small = "".join(f'<br/><font size="8.5" color="#5b6078">{line}</font>' for line in rest)
    return Paragraph(first + small, _styles()[style])


class _Bar(Flowable):
    """One segment for each stage: finished, the one it is at, still to come."""

    def __init__(self, done: list[bool | None], now: Color, width: float) -> None:
        super().__init__()
        self.done, self.now, self.width, self.height = done, now, width, 2.4 * mm

    def draw(self) -> None:
        gap = 1.2 * mm
        each = (self.width - gap * (len(self.done) - 1)) / len(self.done)
        for n, done in enumerate(self.done):
            self.canv.setFillColor(self.now if done is None else FINISHED if done else TO_COME)
            self.canv.roundRect(
                n * (each + gap), 0, each, self.height, self.height / 2, stroke=0, fill=1
            )


def _facts(pairs: list[tuple[str, str]], width: float, columns: int) -> Table:
    """Label over value, side by side."""
    cells: list[Any] = [[_p(label, "label"), _p(value, "strong")] for label, value in pairs]
    cells += [""] * (-len(cells) % columns)
    rows = [cells[n : n + columns] for n in range(0, len(cells), columns)]
    return Table(
        rows,
        colWidths=[width / columns] * columns,
        hAlign="LEFT",
        style=[
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 1 * mm),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5 * mm),
        ],
    )


def _standing(s: Standing, done: list[bool | None]) -> Table:
    behind, front = (HexColor(c) for c in TONES[s.tone])
    inside = WIDTH - 10 * mm
    styles = _styles()
    parts: list[Flowable] = [
        Paragraph(escape(s.headline), ParagraphStyle("said", styles["headline"], textColor=front))
    ]
    if done:
        parts += [Spacer(0, 3 * mm), _Bar(done, front, inside), Spacer(0, 2.5 * mm)]
    facts = [("Stage", f"{s.number} of {s.of}")] if s.of else []
    facts += [
        (label, value[0].upper() + value[1:])  # it reads "the client" inside a sentence
        for label, value in (
            ("Waiting for", s.waiting_for),
            ("Due", day(s.due)),
            ("After this", s.then),
        )
        if value
    ]
    parts.append(_facts(facts, inside, 4))
    if s.holding:
        parts += [
            Spacer(0, 1.5 * mm),
            _p("Still needed", "label"),
            *(Paragraph(escape(h), styles["body"], bulletText="•") for h in s.holding),
        ]
    return Table(
        [[parts]],
        colWidths=[WIDTH],
        style=[
            ("BACKGROUND", (0, 0), (-1, -1), behind),
            ("ROUNDEDCORNERS", [3 * mm] * 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5 * mm),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 4.5 * mm),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4 * mm),
        ],
    )


def _section(s: Section) -> list[Flowable]:
    head: list[Flowable] = [_p(s.title, "title"), *([_p(s.note, "note")] if s.note else [])]
    if s.facts:
        head.append(_facts(s.facts, WIDTH, 3))
    if s.table is None:
        return [Spacer(0, 7 * mm), KeepTogether(head)]
    rows = [
        [_p(h, "label") for h in s.table.heads],
        *([_p(c) for c in row] for row in s.table.rows),
    ]
    table = Table(
        rows,
        colWidths=[w * WIDTH for w in s.table.widths],
        repeatRows=1,
        style=[
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, 0), (-1, -1), 0.5, LINE),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 1.6 * mm),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.8 * mm),
        ],
    )
    # A title is never left alone at the foot of a page.
    return [Spacer(0, 7 * mm), CondPageBreak(38 * mm), *head, table]


class _Pages(Canvas):
    """Draws the top and foot of each page once the number of pages is known."""

    def __init__(self, *args: Any, report: Report, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.report, self.waiting = report, []  # type: ignore[var-annotated]

    def showPage(self) -> None:  # noqa: N802 - reportlab's name
        self.waiting.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        for n, page in enumerate(self.waiting, 1):
            self.__dict__.update(page)
            self._edges(n, len(self.waiting))
            super().showPage()
        super().save()

    def _edges(self, page: int, pages: int) -> None:
        r, top = self.report, A4[1] - 12 * mm
        self.setFont("Strong", 9)
        self.setFillColor(INK)
        self.drawString(MARGIN, top, r.bank)
        self.setFont("Body", 9)
        self.setFillColor(MUTED)
        self.drawRightString(
            A4[0] - MARGIN,
            top,
            "Proposal report" if page == 1 else f"{r.client}, {r.subtitle.split(', started')[0]}",
        )
        foot = Paragraph(escape(r.footer), _styles()["foot"])
        _, height = foot.wrap(WIDTH - 25 * mm, 20 * mm)
        foot.drawOn(self, MARGIN, 14 * mm - height)
        self.setFont("Body", 8)
        self.drawRightString(A4[0] - MARGIN, 14 * mm - 8, f"Page {page} of {pages}")


def render(r: Report) -> bytes:
    with _ONE_AT_A_TIME:
        return _render(r)


def _render(r: Report) -> bytes:
    out = io.BytesIO()
    _styles()
    doc = SimpleDocTemplate(
        out,
        pagesize=A4,
        leftMargin=MARGIN - 6,  # the frame adds 6 points of its own on each side
        rightMargin=MARGIN - 6,
        topMargin=20 * mm,
        bottomMargin=20 * mm,
        title=f"Proposal report, {r.client}",
        author=r.bank,
        subject=r.subtitle,
        creator="Ficium",
        lang="en",
    )
    story: list[Flowable] = [
        _p(r.client, "client"),
        _p(r.subtitle, "subtitle"),
        Spacer(0, 5 * mm),
        _standing(r.standing, r.done),
    ]
    for section in r.sections:
        story += _section(section)
    doc.build(story, canvasmaker=partial(_Pages, report=r))
    return out.getvalue()
