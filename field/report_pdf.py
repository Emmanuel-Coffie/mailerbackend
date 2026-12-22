"""The PDF version of a field visit report: A4, in the app's own type and colours."""

from decimal import Decimal
from html import escape
from pathlib import Path

from django.utils import timezone
from reportlab.lib.colors import HexColor, white
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (BaseDocTemplate, CondPageBreak, Flowable, Frame, KeepTogether, NextPageTemplate, PageTemplate,
                                Paragraph, Spacer, Table, TableStyle)

from . import reports
from .models import Visit
from .reports import DARK, OUTCOME_COLOURS, OUTCOME_TEXT, TEAL

ASSETS = Path(__file__).resolve().parent / 'assets'
for name, filename in (('Field', 'Inter-400.ttf'), ('Field-Bold', 'Inter-700.ttf'), ('Field-Display', 'Manrope-800.ttf')):
    pdfmetrics.registerFont(TTFont(name, ASSETS / filename))
pdfmetrics.registerFontFamily('Field', normal='Field', bold='Field-Bold', italic='Field', boldItalic='Field-Bold')
KNOWN = pdfmetrics.getFont('Field').face.charToGlyph

PAGE_WIDTH, PAGE_HEIGHT = A4
MARGIN = 40
WIDTH = PAGE_WIDTH - 2 * MARGIN
COVER = 176
MAX_VISITS = 500  # Longer lists stay readable in Excel.

INK, MUTED, LINE = HexColor('#1F2F33'), HexColor('#5F6E72'), HexColor('#DDE5E4')
STOPS = ['#2F7A72', '#3D6F9E', '#B07A22', '#86529A', '#3A8A5A', '#B0466A']
TILES = [('#D5EBE6', '#1D4F4B'), ('#D9E6F3', '#24476B'), ('#F6E5C8', '#6B4410'), ('#D8EEDD', '#1F5A37')]

BODY = ParagraphStyle('body', fontName='Field', fontSize=8.6, leading=12, textColor=INK)
SMALL = ParagraphStyle('small', parent=BODY, fontSize=7.8, leading=11, textColor=MUTED)
RIGHT = ParagraphStyle('right', parent=BODY, alignment=TA_RIGHT)
HEAD = ParagraphStyle('head', parent=BODY, fontName='Field-Bold', fontSize=7.8, textColor=HexColor('#1D4F4B'))
HEAD_RIGHT = ParagraphStyle('head-right', parent=HEAD, alignment=TA_RIGHT)
H2 = ParagraphStyle('h2', parent=BODY, fontName='Field-Display', fontSize=13, leading=17, spaceBefore=16, spaceAfter=7)


def clean(value, limit=None):
    """Text people typed, without characters the font cannot draw, safe inside a Paragraph."""
    text = ' '.join(str(value or '').split())
    text = ''.join(char for char in text if ord(char) in KNOWN)
    if limit and len(text) > limit:
        text = text[:limit].rsplit(' ', 1)[0].rstrip(',.;: ') + '…'
    return escape(text)


def money(value):
    return f'GHS {Decimal(value):,.0f}'


def fit(text, font, size, width):
    while size > 7 and pdfmetrics.stringWidth(text, font, size) > width:
        size -= 0.5
    if pdfmetrics.stringWidth(text, font, size) <= width:
        return text, size
    while text and pdfmetrics.stringWidth(text + '…', font, size) > width:
        text = text[:-1]
    return text + '…', size


class Tiles(Flowable):
    """The four headline figures."""

    def __init__(self, figures):
        super().__init__()
        self.figures, self.width, self.height = figures, WIDTH, 66

    def draw(self):
        gap = 10
        width = (WIDTH - gap * 3) / 4
        for index, ((figure, label), (fill, ink)) in enumerate(zip(self.figures, TILES)):
            x = index * (width + gap)
            self.canv.setFillColor(HexColor(fill))
            self.canv.roundRect(x, 0, width, self.height, 9, stroke=0, fill=1)
            self.canv.setFillColor(HexColor(ink))
            self.canv.setFont('Field-Display', 23)
            self.canv.drawString(x + 12, 31, str(figure))
            text, size = fit(label, 'Field', 8.2, width - 22)
            self.canv.setFont('Field', size)
            self.canv.drawString(x + 12, 14, text)


class Bars(Flowable):
    """Visits over time, with the busiest period picked out."""

    def __init__(self, points):
        super().__init__()
        self.points, self.width, self.height = points, WIDTH, 118

    def draw(self):
        canvas, base, top = self.canv, 18, self.height - 14
        peak = max([count for _, count in self.points] + [1])
        slot = WIDTH / len(self.points)
        bar = min(slot * 0.62, 34)
        every = max(1, -(-len(self.points) // 10))
        canvas.setStrokeColor(LINE)
        canvas.line(0, base, WIDTH, base)
        for index, (label, count) in enumerate(self.points):
            middle = slot * (index + 0.5)
            if count:
                height = max(3, (top - base) * count / peak)
                canvas.setFillColor(HexColor(f'#{DARK}' if count == peak else '#7FB3AB'))
                canvas.roundRect(middle - bar / 2, base, bar, height, min(3, bar / 3), stroke=0, fill=1)
                canvas.setFillColor(INK if count == peak else MUTED)
                canvas.setFont('Field-Bold' if count == peak else 'Field', 7.2)
                canvas.drawCentredString(middle, base + height + 4, str(count))
            if index % every == 0:
                canvas.setFillColor(MUTED)
                canvas.setFont('Field', 7.2)
                canvas.drawCentredString(middle, 5, label)


class OutcomeMix(Flowable):
    """One stacked bar with a legend underneath."""

    def __init__(self, outcomes):
        super().__init__()
        self.rows = [(label, outcomes.get(key, 0), OUTCOME_COLOURS[key]) for key, label in Visit.Outcome.choices]
        self.width, self.height = WIDTH, 60

    def draw(self):
        canvas, total, x = self.canv, sum(row[1] for row in self.rows) or 1, 0
        canvas.saveState()
        clip = canvas.beginPath()
        clip.roundRect(0, 44, WIDTH, 13, 6)
        canvas.clipPath(clip, stroke=0)
        for _, count, colour in self.rows:
            width = WIDTH * count / total
            canvas.setFillColor(HexColor(f'#{colour}'))
            canvas.rect(x, 44, max(0, width - 1.5), 13, stroke=0, fill=1)
            x += width
        canvas.restoreState()
        for index, (label, count, colour) in enumerate(self.rows):
            left, line = (index % 3) * WIDTH / 3, 26 - (index // 3) * 17
            canvas.setFillColor(HexColor(f'#{colour}'))
            canvas.circle(left + 4, line + 3, 3.4, stroke=0, fill=1)
            canvas.setFillColor(INK)
            canvas.setFont('Field', 8.4)
            canvas.drawString(left + 13, line, label)
            canvas.setFont('Field-Bold', 8.4)
            canvas.drawRightString(left + WIDTH / 3 - 22, line, f'{count}')


class Meter(Flowable):
    def __init__(self, share, width=90):
        super().__init__()
        self.share, self.width, self.height = share, width, 9

    def draw(self):
        self.canv.setFillColor(HexColor('#EAF0EF'))
        self.canv.roundRect(0, 1, self.width, 5, 2.5, stroke=0, fill=1)
        if self.share > 0:
            self.canv.setFillColor(HexColor(f'#{TEAL}'))
            self.canv.roundRect(0, 1, max(5, self.width * self.share), 5, 2.5, stroke=0, fill=1)


def table(headings, rows, widths, right=()):
    head = [Paragraph(text, HEAD_RIGHT if index in right else HEAD) for index, text in enumerate(headings)]
    made = Table([head, *rows], colWidths=widths, repeatRows=1)
    made.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), HexColor('#E7F1EF')),
        ('LINEBELOW', (0, 1), (-1, -1), 0.5, LINE),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 7), ('RIGHTPADDING', (0, 0), (-1, -1), 7),
        ('TOPPADDING', (0, 0), (-1, -1), 6), ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    return made


def ranking(heading, column, rows):
    top = max([row['visits'] for row in rows] + [1])
    body = [[Paragraph(f'<b>{clean(row["name"], 60)}</b>', BODY), Meter(row['visits'] / top),
             *[Paragraph(str(value), RIGHT) for value in (row['visits'], row['organizations'], row['new_organizations'],
                                                          row['proposals_requested'], row['deals_won'],
                                                          f'{Decimal(row["deal_value_won"]):,.0f}')]] for row in rows]
    widths = [135, 104, 40, 43, 38, 57, 38]
    made = table([column, '', 'Visits', 'Places', 'New', 'Proposals', 'Won', 'GHS won'], body,
                 [*widths, WIDTH - sum(widths)], right=range(2, 8))
    return [CondPageBreak(110), Paragraph(heading, H2), made]


def outcome_text(visit):
    return Paragraph(f'<font color="#{OUTCOME_TEXT[visit.outcome]}"><b>{visit.get_outcome_display()}</b></font>', BODY)


def visit_row(visit):
    when = timezone.localtime(visit.visited_at)
    place = visit.organization
    detail = []
    if visit.met_name:
        role = f', {clean(visit.met_role, 60)}' if visit.met_role else ''
        detail.append(f'Met <b>{clean(visit.met_name, 80)}</b>{role}.')
    if visit.notes:
        detail.append(clean(visit.notes, 320))
    if visit.next_step or visit.follow_up_on:
        due = f' ({reports.short_date(visit.follow_up_on)})' if visit.follow_up_on else ''
        detail.append(f'<b>Next:</b> {clean(visit.next_step, 160) or "Follow up"}{due}')
    outcome = [outcome_text(visit)]
    if visit.deal_value:
        outcome.append(Paragraph(money(visit.deal_value), SMALL))
    return [
        [Paragraph(f'<b>{when.day} {when:%b}</b>', BODY), Paragraph(f'{when:%H:%M}', SMALL)],
        [Paragraph(f'<b>{clean(place.name, 90)}</b>', BODY),
         Paragraph(f'{clean(place.town, 40)}, {place.region}<br/>{visit.get_purpose_display()}', SMALL)],
        Paragraph('<br/>'.join(clean(name, 40) for name in reports.names(visit)), BODY),
        outcome,
        Paragraph('<br/>'.join(detail) or '–', BODY),
    ]


def write(report, output):
    totals = report.numbers['totals']

    def route(canvas, y):
        canvas.saveState()
        canvas.setStrokeColor(HexColor('#5E807C'))
        canvas.setDash(3, 3)
        canvas.line(MARGIN, y, PAGE_WIDTH - MARGIN, y)
        canvas.setDash()
        for index, colour in enumerate(STOPS):
            x = MARGIN + 5 + index * (WIDTH - 10) / (len(STOPS) - 1)
            canvas.setFillColor(HexColor(f'#{DARK}'))
            canvas.circle(x, y, 8, stroke=0, fill=1)
            canvas.setFillColor(HexColor(colour))
            canvas.circle(x, y, 5, stroke=0, fill=1)
        canvas.restoreState()

    def footer(canvas, document):
        canvas.setFillColor(MUTED)
        canvas.setFont('Field', 7.5)
        canvas.drawString(MARGIN, 24, f'GreenHaul Field. Made by {fit(report.made_by, "Field", 7.5, 200)[0]} on '
                                      f'{reports.short_date(report.made_at)} at {report.made_at:%H:%M}.')
        canvas.drawRightString(PAGE_WIDTH - MARGIN, 24, f'Page {document.page}')

    def cover(canvas, document):
        canvas.setFillColor(HexColor(f'#{DARK}'))
        canvas.rect(0, PAGE_HEIGHT - COVER, PAGE_WIDTH, COVER, stroke=0, fill=1)
        canvas.drawImage(str(ASSETS / 'mark.png'), MARGIN, PAGE_HEIGHT - 60, 26, 26, mask='auto')
        canvas.setFillColor(white)
        canvas.setFont('Field-Bold', 10.5)
        canvas.drawString(MARGIN + 35, PAGE_HEIGHT - 51, 'GreenHaul Field')
        title = ''.join(char for char in report.title if ord(char) in KNOWN)
        manrope = pdfmetrics.getFont('Field-Display').face.charToGlyph
        font = 'Field-Display' if all(ord(char) in manrope for char in title) else 'Field-Bold'
        title, size = fit(title, font, 26, WIDTH)
        canvas.setFont(font, size)
        canvas.drawString(MARGIN, PAGE_HEIGHT - 101, title)
        canvas.setFillColor(HexColor('#B4C9C6'))
        canvas.setFont('Field', 11)
        canvas.drawString(MARGIN, PAGE_HEIGHT - 121, report.period)
        route(canvas, PAGE_HEIGHT - 150)
        footer(canvas, document)

    def later(canvas, document):
        canvas.setFillColor(HexColor(f'#{DARK}'))
        canvas.rect(0, PAGE_HEIGHT - 6, PAGE_WIDTH, 6, stroke=0, fill=1)
        canvas.setFillColor(MUTED)
        canvas.setFont('Field', 7.8)
        canvas.drawString(MARGIN, PAGE_HEIGHT - 27, fit(report.title, 'Field', 7.8, WIDTH / 2)[0])
        canvas.drawRightString(PAGE_WIDTH - MARGIN, PAGE_HEIGHT - 27, report.period)
        footer(canvas, document)

    box = dict(leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    document = BaseDocTemplate(output, pagesize=A4, title=f'{report.title}, {report.period}', author='GreenHaul Field',
                               lang='en-GB')
    document.addPageTemplates([
        PageTemplate('cover', [Frame(MARGIN, 44, WIDTH, PAGE_HEIGHT - COVER - 44 - 20, **box)], onPage=cover),
        PageTemplate('later', [Frame(MARGIN, 44, WIDTH, PAGE_HEIGHT - 44 - 42, **box)], onPage=later),
    ])

    won = Decimal(totals['deal_value_won'])
    story = [NextPageTemplate('later'), Tiles([
        (totals['visits'], 'visits'),
        (totals['organizations'], f'places reached, {totals["new_organizations"]} new'),
        (totals['proposals_requested'], 'proposals requested'),
        (totals['deals_won'], f'deals won, {money(won)}' if won else 'deals won'),
    ])]
    if not report.visits:
        story += [Spacer(1, 40), Paragraph('No visits were logged in this period.', H2),
                  Paragraph('Choose a longer period, or a different team, and download the report again.', BODY)]
        document.build(story)
        return

    heading, points = reports.trend(report)
    story += [KeepTogether([Paragraph(heading, H2), Bars(points)]),
              KeepTogether([Paragraph('How the visits went', H2), OutcomeMix(totals['outcomes'])])]
    if report.numbers.get('teams'):
        story += ranking('Teams', 'Team', report.numbers['teams'])
    if report.numbers.get('people'):
        story += ranking('People', 'Person', report.numbers['people'])

    if report.scope['type'] != 'me':
        story += [CondPageBreak(120), Paragraph('Most visited places', H2), table(
            ['Place', 'Town and region', 'Visits', 'Latest outcome'],
            [[Paragraph(f'<b>{clean(row["place"].name, 90)}</b>', BODY),
              Paragraph(f'{clean(row["place"].town, 40)}, {row["place"].region}', BODY), Paragraph(str(row['visits']), RIGHT),
              outcome_text(row['latest'])] for row in reports.places(report)[:10]],
            [205, 155, 45, WIDTH - 405], right=(2,))]

    if report.follow_ups:
        today = timezone.localdate()
        rows = []
        for visit in report.follow_ups[:40]:
            late = visit.follow_up_on < today
            due = reports.short_date(visit.follow_up_on)
            rows.append([Paragraph(f'<font color="#9B2C2C"><b>{due}</b></font><br/>Overdue' if late else f'<b>{due}</b>', BODY),
                         Paragraph(f'<b>{clean(visit.organization.name, 90)}</b>', BODY),
                         Paragraph(clean(visit.next_step, 160) or 'Follow up', BODY),
                         Paragraph(', '.join(clean(name, 40) for name in reports.names(visit)), BODY)])
        story += [CondPageBreak(120), Paragraph('Open follow-ups', H2),
                  table(['Due', 'Place', 'Next step', 'Who went'], rows, [72, 150, 170, WIDTH - 392])]
        if len(report.follow_ups) > 40:
            story += [Spacer(1, 6), Paragraph(f'The first 40 of {len(report.follow_ups)}. The Excel version lists them all.', SMALL)]

    story += [CondPageBreak(160), Paragraph('Every visit', H2)]
    if len(report.visits) > MAX_VISITS:
        story += [Paragraph(f'The latest {MAX_VISITS} of {len(report.visits)} visits. The Excel version lists them all.', SMALL),
                  Spacer(1, 6)]
    story.append(table(['Date', 'Place', 'Who went', 'Outcome', 'What happened'],
                       [visit_row(visit) for visit in report.visits[:MAX_VISITS]], [46, 118, 84, 82, WIDTH - 330]))
    document.build(story)
