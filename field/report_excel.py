"""The Excel version of a field visit report."""

from decimal import Decimal
from math import ceil

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.series import DataPoint
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import reports
from .models import Visit
from .reports import DARK, OUTCOME_COLOURS, OUTCOME_TEXT, TEAL

LINE = Side(style='thin', color='DDE5E4')
BAND = PatternFill('solid', fgColor='F4F8F7')
SOFT = PatternFill('solid', fgColor='D5EBE6')
MUTED = '5F6E72'
TILES = [('D5EBE6', '1D4F4B'), ('D9E6F3', '24476B'), ('F6E5C8', '6B4410'), ('D8EEDD', '1F5A37')]


def put(cell, value):
    """Write a value. Text people typed is always stored as text, so it can never run as a formula."""
    if isinstance(value, str):
        cell.value = ILLEGAL_CHARACTERS_RE.sub('', value)
        cell.data_type = 's'
    else:
        cell.value = value
    return cell


def local(value):
    return timezone.localtime(value).replace(tzinfo=None, second=0, microsecond=0)


def add_table(book, title, columns, rows, colour_column=None, note=''):
    """A sheet with a styled header row, filters, zebra rows and frozen headings.

    columns: (heading, width, kind) where kind is text, wrap, number, money, date or datetime.
    """
    sheet = book.create_sheet(title)
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.tabColor = TEAL
    formats = {'money': '#,##0.00', 'number': '#,##0', 'date': 'd mmm yyyy', 'datetime': 'd mmm yyyy, hh:mm'}
    for index, (heading, width, kind) in enumerate(columns, 1):
        cell = put(sheet.cell(1, index), heading)
        cell.font = Font(name='Calibri', bold=True, color='FFFFFF', size=11)
        cell.fill = PatternFill('solid', fgColor=DARK)
        cell.alignment = Alignment(vertical='center', horizontal='right' if kind in ('number', 'money') else 'left',
                                   wrap_text=True)
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.row_dimensions[1].height = 30
    for number, values in enumerate(rows, 2):
        for index, (value, (_, _, kind)) in enumerate(zip(values, columns), 1):
            cell = put(sheet.cell(number, index), value)
            cell.font = Font(name='Calibri', size=11, bold=index == 1)
            cell.alignment = Alignment(vertical='top', wrap_text=kind == 'wrap',
                                       horizontal='right' if kind in ('number', 'money') else 'left')
            cell.border = Border(bottom=LINE)
            if number % 2:
                cell.fill = BAND
            if kind in formats:
                cell.number_format = formats[kind]
            if colour_column == index:
                key = next((k for k, label in Visit.Outcome.choices if label == value), None)
                cell.font = Font(name='Calibri', size=11, bold=True, color=OUTCOME_TEXT.get(key, MUTED))
    last = max(len(rows) + 1, 2)
    if not rows:
        put(sheet.cell(2, 1), note or 'Nothing in this period.').font = Font(name='Calibri', italic=True, color=MUTED)
    else:
        sheet.auto_filter.ref = f'A1:{get_column_letter(len(columns))}{last}'
    sheet.freeze_panes = 'B2'
    sheet.print_title_rows = '1:1'
    sheet.page_setup.orientation = 'landscape'
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    return sheet


def bar_chart(sheet, title, labels, values, anchor, *, peak, horizontal=False, colours=None):
    chart = BarChart()
    chart.type = 'bar' if horizontal else 'col'
    chart.title = title
    chart.title.overlay = False
    chart.legend = None
    chart.gapWidth = 45
    chart.width, chart.height = 11.6, 8.6
    chart.add_data(values, titles_from_data=False)
    chart.set_categories(labels)
    chart.x_axis.delete = False
    chart.y_axis.delete = horizontal  # The labels on the bars already say the numbers.
    chart.y_axis.majorUnit = max(1, ceil(peak / 5))
    chart.y_axis.scaling.min = 0
    chart.y_axis.majorGridlines = None
    chart.y_axis.number_format = '0'
    if horizontal:
        chart.x_axis.scaling.orientation = 'maxMin'
        chart.dataLabels = DataLabelList(showVal=True, showSerName=False, showCatName=False, showLegendKey=False)
    series = chart.series[0]
    series.graphicalProperties.solidFill = TEAL
    series.graphicalProperties.line.solidFill = TEAL
    for index, colour in enumerate(colours or []):
        point = DataPoint(idx=index)
        point.graphicalProperties.solidFill = colour
        point.graphicalProperties.line.solidFill = colour
        series.dPt.append(point)
    sheet.add_chart(chart, anchor)


def summary_sheet(sheet, report):
    sheet.title = 'Summary'
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.tabColor = DARK
    for column in range(1, 14):  # pairs of label and figure columns with a narrow gap between them
        sheet.column_dimensions[get_column_letter(column)].width = (3, 19, 10)[(column - 1) % 3]
    for row in range(1, 5):
        for column in range(1, 14):
            sheet.cell(row, column).fill = PatternFill('solid', fgColor=DARK)
    sheet.row_dimensions[1].height = 10
    sheet.row_dimensions[2].height = 30
    put(sheet['B2'], report.title).font = Font(name='Calibri', size=20, bold=True, color='FFFFFF')
    put(sheet['B3'], report.period).font = Font(name='Calibri', size=12, color='D5EBE6')
    put(sheet['B4'], f'GreenHaul Field. Made by {report.made_by}, {local(report.made_at):%d %b %Y at %H:%M}').font = Font(
        name='Calibri', size=10, color='B4C9C6')

    totals = report.numbers['totals']
    tiles = [('Visits', totals['visits'], '#,##0'),
             (f'Places reached, {totals["new_organizations"]} new', totals['organizations'], '#,##0'),
             ('Proposals requested', totals['proposals_requested'], '#,##0'),
             (f'Deals won, GHS {Decimal(totals["deal_value_won"]):,.0f}', totals['deals_won'], '#,##0')]
    sheet.row_dimensions[6].height = 34
    sheet.row_dimensions[7].height = 20
    for index, ((label, value, number_format), (fill, ink)) in enumerate(zip(tiles, TILES)):
        first = 2 + index * 3
        for row in (6, 7):
            sheet.merge_cells(start_row=row, end_row=row, start_column=first, end_column=first + 1)
            for column in (first, first + 1):
                sheet.cell(row, column).fill = PatternFill('solid', fgColor=fill)
        figure = put(sheet.cell(6, first), value)
        figure.font = Font(name='Calibri', size=20, bold=True, color=ink)
        figure.number_format = number_format
        figure.alignment = Alignment(horizontal='left', vertical='center', indent=1, shrink_to_fit=True)
        caption = put(sheet.cell(7, first), label)
        caption.font = Font(name='Calibri', size=10, color=ink)
        caption.alignment = Alignment(horizontal='left', vertical='center', indent=1, shrink_to_fit=True)

    # The figures behind the charts sit underneath them, where people can check or reuse them.
    start = 28
    heading, points = reports.trend(report)
    outcomes = [(label, totals['outcomes'].get(key, 0), OUTCOME_COLOURS[key]) for key, label in Visit.Outcome.choices]
    regions = [(row['region'], row['visits']) for row in report.numbers['regions']]
    blocks = [(2, heading, points), (5, 'Outcomes', outcomes), (8, 'Regions', regions)]
    for column, title, rows in blocks:
        for offset, text in enumerate((title, 'Visits')):
            cell = put(sheet.cell(start, column + offset), text)
            cell.font = Font(name='Calibri', bold=True, color='1D4F4B')
            cell.fill = SOFT
        for number, row in enumerate(rows, start + 1):
            put(sheet.cell(number, column), row[0]).border = Border(bottom=LINE)
            put(sheet.cell(number, column + 1), row[1]).border = Border(bottom=LINE)
    if points:
        bar_chart(sheet, heading, Reference(sheet, min_col=2, min_row=start + 1, max_row=start + len(points)),
                  Reference(sheet, min_col=3, min_row=start + 1, max_row=start + len(points)), 'B9',
                  peak=max(count for _, count in points))
    bar_chart(sheet, 'Outcomes', Reference(sheet, min_col=5, min_row=start + 1, max_row=start + len(outcomes)),
              Reference(sheet, min_col=6, min_row=start + 1, max_row=start + len(outcomes)), 'H9',
              peak=max(row[1] for row in outcomes), horizontal=True, colours=[row[2] for row in outcomes])
    sheet.page_setup.orientation = 'landscape'
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToHeight = 1
    sheet.sheet_properties.pageSetUpPr.fitToPage = True


SCORE_COLUMNS = [('Visits', 10, 'number'), ('Places', 10, 'number'), ('New places', 12, 'number'),
                 ('Proposals', 12, 'number'), ('Deals won', 12, 'number'), ('Value won (GHS)', 18, 'money')]


def scores(rows):
    return [[row['name'], row['visits'], row['organizations'], row['new_organizations'], row['proposals_requested'],
             row['deals_won'], Decimal(row['deal_value_won'])] for row in rows]


def write(report, output):
    book = Workbook()
    book.properties.title = f'{report.title}, {report.period}'
    book.properties.creator = 'GreenHaul Field'
    summary_sheet(book.active, report)

    add_table(book, 'Visits', [
        ('Place', 30, 'wrap'), ('Date', 20, 'datetime'), ('Type of place', 20, 'text'), ('Town', 16, 'text'),
        ('Region', 16, 'text'), ('Who went', 28, 'wrap'), ('Team', 16, 'text'), ('Purpose', 20, 'text'),
        ('Outcome', 20, 'text'), ('Interest (1 to 5)', 11, 'number'), ('Person met', 22, 'wrap'), ('Their role', 20, 'wrap'),
        ('Notes', 55, 'wrap'), ('Next step', 32, 'wrap'), ('Follow up on', 14, 'date'), ('Deal value (GHS)', 16, 'money'),
        ('Reported by', 20, 'text'),
    ], [[
        visit.organization.name, local(visit.visited_at), visit.organization.get_kind_display(), visit.organization.town,
        visit.organization.region, ', '.join(reports.names(visit)), visit.team.name if visit.team_id else 'Solo',
        visit.get_purpose_display(), visit.get_outcome_display(), visit.interest, visit.met_name, visit.met_role,
        visit.notes, visit.next_step, visit.follow_up_on, visit.deal_value, reports.display_name(visit.author),
    ] for visit in report.visits], colour_column=9, note='No visits in this period.')

    if 'people' in report.numbers:
        add_table(book, 'People', [('Person', 28, 'text'), *SCORE_COLUMNS], scores(report.numbers['people']))
    if 'teams' in report.numbers:
        add_table(book, 'Teams', [('Team', 28, 'text'), *SCORE_COLUMNS], scores(report.numbers['teams']))

    add_table(book, 'Places', [
        ('Place', 32, 'wrap'), ('Type', 20, 'text'), ('Sector', 18, 'text'), ('Town', 16, 'text'), ('Region', 16, 'text'),
        ('Visits', 9, 'number'), ('Last visit', 20, 'datetime'), ('Latest outcome', 20, 'text'), ('Contact', 24, 'wrap'),
        ('Contact role', 20, 'wrap'), ('Phone', 16, 'text'), ('Email', 28, 'text'),
    ], [[
        row['place'].name, row['place'].get_kind_display(), row['place'].sector, row['place'].town, row['place'].region,
        row['visits'], local(row['latest'].visited_at), row['latest'].get_outcome_display(), row['place'].contact_name,
        row['place'].contact_role, row['place'].contact_phone, row['place'].contact_email,
    ] for row in reports.places(report)], colour_column=8, note='No places visited in this period.')

    add_table(book, 'Follow-ups', [
        ('Place', 32, 'wrap'), ('Due', 14, 'date'), ('Next step', 45, 'wrap'), ('Who went', 28, 'wrap'),
        ('Last outcome', 20, 'text'), ('Person met', 22, 'wrap'),
    ], [[visit.organization.name, visit.follow_up_on, visit.next_step, ', '.join(reports.names(visit)),
         visit.get_outcome_display(), visit.met_name] for visit in report.follow_ups],
        colour_column=5, note='No open follow-ups from this period.')
    book.save(output)
