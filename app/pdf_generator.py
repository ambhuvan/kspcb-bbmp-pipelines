"""Plain-language resident translator and the printable grievance dossier."""
from __future__ import annotations
import functools
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import CondPageBreak, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from . import config, engine
from .loader import IST
SAMPLE_NOTICE = ''
NOT_OFFICIAL = 'Resident-prepared document. Not issued or endorsed by BBMP, the Greater Bengaluru Authority, KSPCB, CPCB or the police.'
DOSSIER_TITLE = 'BBMP Sahaaya 2.0 Grievance Dossier'
WATERMARK = ''
PM_NAMES = {'pm25': ('Fine dust (PM2.5)', 'PM2.5'), 'pm10': ('Inhalable dust (PM10)', 'PM10')}
UNIT = 'µg/m³'
INK = colors.HexColor('#191919')
MUTED = colors.HexColor('#5f6368')
HEADER_FILL = colors.HexColor('#1e293b')
SOFT_FILL = colors.HexColor('#f1f5f9')
RULE_LINE = colors.HexColor('#cbd5e1')
ALERT_FILL = colors.HexColor('#fdecec')
ALERT_LINE = colors.HexColor('#dc3c3d')
CONTENT_WIDTH = A4[0] - 32 * mm

class NoDataError(ValueError):
    """Raised when a dossier is requested for a station without readings."""

def fmt_date(value: str) -> str:
    return datetime.fromisoformat(value[:10]).strftime('%d %b %Y')

def fmt_moment(value: str) -> str:
    return datetime.fromisoformat(value).strftime('%d %b %Y %H:%M')

def plural(count: int, word: str) -> str:
    return f'{count} {word}' if count == 1 else f'{count} {word}s'

def window_dates(evaluation: Dict) -> Tuple[str, str]:
    """First and last calendar date covered by the data."""
    window = evaluation['window']
    last = datetime.fromisoformat(window['end']) - timedelta(hours=1)
    return (window['start'][:10], last.date().isoformat())

def noise_sentence(evaluation: Dict, period: str) -> str:
    station = evaluation['station']
    noise = evaluation['noise']
    ward = f"Ward {station['ward_no']} ({station['name']})"
    label = 'Nighttime' if period == 'night' else 'Daytime'
    limit = evaluation['limits'][period]
    zone = engine.ZONE_LABELS[station['zone']]
    recorded = noise[f'{period}_hours']
    if not recorded:
        return f'No {label.lower()} noise readings were available for {ward}.'
    hours = noise[f'{period}_breach_hours']
    if not hours:
        return f"{label} noise in {ward} stayed within the {limit:g} dB {zone} legal limit in all {plural(recorded, 'hour')} recorded."
    count = noise['breach_nights' if period == 'night' else 'breach_days']
    return f"{label} noise in {ward} exceeded the {limit:g} dB {zone} legal limit for {plural(hours, 'hour')} across {plural(count, period)}, peaking at {noise[period + '_peak_db']:.1f} dB."

def _period_average_sentence(evaluation: Dict, period: str) -> Optional[str]:
    noise = evaluation['noise']
    assessed = noise[f'{period}_periods_assessed']
    if not assessed or not noise[f'{period}_breach_hours']:
        return None
    over = noise[f'{period}_periods_over']
    if over:
        finding = f'noise was above the limit on {over} of {plural(assessed, period)} with enough data'
    else:
        which = f'the one {period}' if assessed == 1 else f'all {assessed} {period}s'
        finding = f'noise was not above the limit on {which} with enough data'
    return f"Averaged over the whole {period}, {finding} (combined {period} average {noise[period + '_leq']:.1f} dB, limit {evaluation['limits'][period]:g} dB)."

def pm_sentence(evaluation: Dict, pollutant: str) -> str:
    data = evaluation['pm'][pollutant]
    name = PM_NAMES[pollutant][0]
    if not data['days']:
        return f'{name}: no readings were available.'
    if not data['valid_days']:
        return f'{name}: no day had the {engine.MIN_HOURS_24H} hourly readings needed to compare with the 24-hour limit.'
    if data['exceed_days']:
        return f"{name} was above the {data['limit']:g} {UNIT} 24-hour standard on {data['exceed_days']} of {plural(data['valid_days'], 'day')}, with a highest daily average of {data['peak_mean']:.1f} {UNIT}."
    return f"{name} stayed within the {data['limit']:g} {UNIT} 24-hour standard on all {plural(data['valid_days'], 'day')} assessed (highest daily average {data['peak_mean']:.1f} {UNIT})."

def plain_language_summary(evaluation: Dict) -> Dict:
    """Short non-technical findings plus a paste-ready grievance text."""
    station = evaluation['station']
    noise = evaluation['noise']
    synthetic = evaluation['provenance'] == 'synthetic'
    if evaluation['status'] == 'NO_DATA':
        text = f"There is not enough data to assess {station['name']} (Ward {station['ward_no']})."
        return {'headline': text, 'points': [text], 'facts': [], 'requests': [], 'has_breach': False, 'complaint_text': (SAMPLE_NOTICE + '\n\n' if synthetic else '') + text}
    noise_breach = noise['breach_hours'] > 0
    pm_breach = any((evaluation['pm'][p]['exceed_days'] for p in evaluation['pm']))
    points: List[str] = []
    facts: List[str] = []

    def add(text: Optional[str], in_complaint: bool=True) -> None:
        if text:
            points.append(text)
            if in_complaint:
                facts.append(text)
    add(noise_sentence(evaluation, 'night'), noise['night_breach_hours'] > 0)
    if any((p['period'] == 'night' and p['breach_hours'] and (p['hours'] < p['expected_hours']) for p in evaluation['periods'])):
        add('The night count includes nights only partly covered by the data, for example at the start or end of the period.')
    add(_period_average_sentence(evaluation, 'night'))
    add(noise_sentence(evaluation, 'day'), noise['day_breach_hours'] > 0)
    add(_period_average_sentence(evaluation, 'day'))
    if noise_breach:
        worst = f"At its worst, noise was {noise['max_margin_db']:.1f} dB over the legal limit."
        if noise['max_margin_db'] >= 5:
            worst += ' As a rule of thumb, a 10 dB rise sounds about twice as loud.'
        add(worst)
        if evaluation['episodes']:
            longest = max(evaluation['episodes'], key=lambda e: (e['hours'], e['max_margin_db']))
            add(f"The longest unbroken breach lasted {plural(longest['hours'], 'hour')}, from {fmt_moment(longest['start'])} to {fmt_moment(longest['end'])}.")
        if noise['rule7_hours']:
            add(f"In {plural(noise['rule7_hours'], 'hour')} the level was 10 dB or more above the limit. Rule 7(1) of the Noise Rules allows a person to complain to the authority at this level.")
        else:
            add('No hour reached 10 dB above the limit, the level at which Rule 7(1) allows a complaint on noise level alone. Rule 7(1) also covers breaches of night-time restrictions, which these readings cannot show.', in_complaint=False)
    for pollutant in ('pm25', 'pm10'):
        add(pm_sentence(evaluation, pollutant), evaluation['pm'][pollutant]['exceed_days'] > 0)
    if noise['night_breach_hours']:
        headline = noise_sentence(evaluation, 'night')
    elif noise['day_breach_hours']:
        headline = noise_sentence(evaluation, 'day')
    elif pm_breach:
        pollutant = 'pm25' if evaluation['pm']['pm25']['exceed_days'] else 'pm10'
        headline = pm_sentence(evaluation, pollutant)
    else:
        headline = f"No exceedance was found near {station['name']} (Ward {station['ward_no']}) in the data assessed."
    requests: List[str] = []
    if noise_breach:
        requests.append('Measure noise with a calibrated sound level meter at this location during the breach hours.')
        requests.append('Identify the source and act under the Noise Pollution (Regulation and Control) Rules, 2000.')
    if pm_breach:
        requests.append('Inspect nearby dust and emission sources (construction, road dust, open burning, industry, traffic) and take corrective action.')
    if requests:
        requests.append('Reply with the action taken and a complaint reference number.')
    first, last = window_dates(evaluation)
    period_text = f"{fmt_date(first)} to {fmt_date(last)} ({plural(evaluation['window']['hours_with_data'], 'hour')} with readings)"
    lines: List[str] = [SAMPLE_NOTICE, ''] if synthetic else []
    if not requests:
        lines += [f"No exceedance of the noise limits or 24-hour dust standards was found for {station['name']}, Ward {station['ward_no']} ({station['ward_name']}), for {period_text}. This data does not support a grievance."]
    else:
        topic = ' and '.join((t for t, flag in (('noise', noise_breach), ('dust', pm_breach)) if flag))
        addressee = 'Jurisdictional Police (noise authority) and KSPCB Regional Officer' if noise_breach else 'KSPCB Regional Officer'
        lines += [f"Subject: Legal {topic} limits exceeded near the {station['name']} monitoring point, Ward {station['ward_no']} ({station['ward_name']})", f'To: {addressee}', 'Copy: Ward office, through the Sahaaya grievance channel', '', f'Data period: {period_text}.', 'Ward number follows the legacy BBMP 198-ward list.', '', 'What the readings show:']
        lines += [f'{i}. {text}' for i, text in enumerate(facts, start=1)]
        lines += ['', 'Action requested:']
        lines += [f'{i}. {text}' for i, text in enumerate(requests, start=1)]
        lines += ['', f"These readings are for one monitoring point (reference {station['station_id']}). On their own they do not identify the source or the level at a particular home."]
    return {'headline': headline, 'points': points, 'facts': facts, 'requests': requests, 'has_breach': noise_breach or pm_breach, 'complaint_text': '\n'.join(x for x in lines if isinstance(x, str) and x.strip())}

def statutory_rules(evaluation: Dict) -> List[str]:
    """The legal provisions that the readings appear to breach."""
    station = evaluation['station']
    noise = evaluation['noise']
    limits = evaluation['limits']
    rules: List[str] = []
    if noise['breach_hours']:
        rules.append(f"Noise Pollution (Regulation and Control) Rules, 2000, Rule 4(1) read with the Schedule: {engine.ZONE_LABELS[station['zone']]} limits of {limits['day']:g} dB(A) Leq by day (06:00-22:00) and {limits['night']:g} dB(A) Leq by night (22:00-06:00) appear to be exceeded.")
    if noise['rule7_hours']:
        rules.append(f"Rule 7(1): {plural(noise['rule7_hours'], 'hour')} at 10 dB(A) or more above the standard, the level at which a complaint may be made to the authority.")
    exceeded = [f"{PM_NAMES[p][1]} ({evaluation['pm'][p]['limit']:g} {UNIT})" for p in evaluation['pm'] if evaluation['pm'][p]['exceed_days']]
    if exceeded:
        rules.append(f"National Ambient Air Quality Standards, CPCB notification of 18 November 2009 under the Air (Prevention and Control of Pollution) Act, 1981: 24-hour value exceeded for {' and '.join(exceeded)}.")
    return rules

def _printable(text: object) -> str:
    """The built-in PDF fonts cover Windows-1252; other characters become '?'."""
    return str(text).encode('cp1252', 'replace').decode('cp1252')

def _styles() -> Dict[str, ParagraphStyle]:
    base = ParagraphStyle('body', fontName='Helvetica', fontSize=9, leading=12.5, textColor=INK)
    return {'body': base, 'title': ParagraphStyle('title', parent=base, fontName='Helvetica-Bold', fontSize=17, leading=21), 'muted': ParagraphStyle('muted', parent=base, textColor=MUTED, fontSize=8, leading=10.5), 'h2': ParagraphStyle('h2', parent=base, fontName='Helvetica-Bold', fontSize=11.5, leading=15, spaceBefore=9, spaceAfter=5, keepWithNext=True), 'bullet': ParagraphStyle('bullet', parent=base, leftIndent=12, bulletIndent=2), 'cell': ParagraphStyle('cell', parent=base, fontSize=8, leading=10), 'cellbold': ParagraphStyle('cellbold', parent=base, fontName='Helvetica-Bold', fontSize=8, leading=10), 'metric': ParagraphStyle('metric', parent=base, fontName='Helvetica-Bold', fontSize=15, leading=18, alignment=1), 'metriclabel': ParagraphStyle('metriclabel', parent=base, fontSize=7.5, leading=9, textColor=MUTED, alignment=1), 'alert': ParagraphStyle('alert', parent=base, fontName='Helvetica-Bold', fontSize=9.5, leading=13)}

def _p(text: object, style: ParagraphStyle, **kwargs) -> Paragraph:
    return Paragraph(escape(_printable(text)), style, **kwargs)

def _data_table(rows: List[List[object]], widths: List[float], styles: Dict, highlight: Optional[List[int]]=None) -> Table:
    cells = [[_p(value, styles['cellbold' if index == 0 else 'cell']) for value in row] for index, row in enumerate(rows)]
    table = Table(cells, colWidths=widths, repeatRows=1, hAlign='LEFT')
    commands = [('BACKGROUND', (0, 0), (-1, 0), SOFT_FILL), ('LINEBELOW', (0, 0), (-1, -1), 0.4, RULE_LINE), ('LINEABOVE', (0, 0), (-1, 0), 0.8, HEADER_FILL), ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('TOPPADDING', (0, 0), (-1, -1), 2.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 3)]
    for row_index in highlight or []:
        commands.append(('BACKGROUND', (0, row_index), (-1, row_index), ALERT_FILL))
    table.setStyle(TableStyle(commands))
    return table

def _metrics_box(evaluation: Dict, styles: Dict) -> Table:
    noise = evaluation['noise']
    pm = evaluation['pm']

    def level(value: Optional[float]) -> str:
        return 'n/a' if value is None else f'{value:.1f} dB'

    def ratio(item: Dict) -> str:
        return f"{item['exceed_days']} of {item['valid_days']}" if item['valid_days'] else 'n/a'
    items = [(noise['breach_hours'], 'total noise breach hours'), (noise['night_breach_hours'], f"night breach hours ({plural(noise['breach_nights'], 'night')})"), (noise['day_breach_hours'], f"day breach hours ({plural(noise['breach_days'], 'day')})"), (noise['longest_run_hours'], 'longest unbroken breach (hours)'), (level(noise['peak_db']), 'peak hourly level'), (level(noise['avg_db']), 'average level (Leq, all hours)'), (f"+{noise['max_margin_db']:.1f} dB" if noise['breach_hours'] else 'none', 'largest excess over limit'), (noise['rule7_hours'], 'hours 10 dB or more over'), (level(noise['day_leq']), f"day Leq (limit {evaluation['limits']['day']:g})"), (level(noise['night_leq']), f"night Leq (limit {evaluation['limits']['night']:g})"), (ratio(pm['pm25']), 'days over PM2.5 limit'), (ratio(pm['pm10']), 'days over PM10 limit')]
    rows = []
    for start in range(0, len(items), 4):
        rows.append([[_p(value, styles['metric']), _p(label, styles['metriclabel'])] for value, label in items[start:start + 4]])
    table = Table(rows, colWidths=[CONTENT_WIDTH / 4] * 4)
    table.setStyle(TableStyle([('BOX', (0, 0), (-1, -1), 1, HEADER_FILL), ('INNERGRID', (0, 0), (-1, -1), 0.4, RULE_LINE), ('BACKGROUND', (0, 0), (-1, -1), SOFT_FILL), ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('TOPPADDING', (0, 0), (-1, -1), 5), ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]))
    return table

class _DossierCanvas(canvas.Canvas):
    """Adds the header band, footer, 'Page X of Y' and the sample watermark."""

    def __init__(self, *args, watermark: str='', reference: str='', **kwargs):
        super().__init__(*args, **kwargs)
        self._page_states: List[Dict] = []
        self._watermark = watermark
        self._reference = reference

    def showPage(self):
        self._page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._page_states)
        for state in self._page_states:
            self.__dict__.update(state)
            self._decorate(total)
            super().showPage()
        super().save()

    def _decorate(self, total: int) -> None:
        width, height = A4
        self.saveState()
        self.setFillColor(HEADER_FILL)
        self.rect(0, height - 13 * mm, width, 13 * mm, stroke=0, fill=1)
        self.setFillColor(colors.white)
        self.setFont('Helvetica-Bold', 9)
        self.drawString(16 * mm, height - 8.2 * mm, DOSSIER_TITLE)
        self.setFont('Helvetica', 8)
        self.drawRightString(width - 16 * mm, height - 8.2 * mm, self._reference)
        self.setFillColor(MUTED)
        self.setFont('Helvetica', 6.8)
        self.drawString(16 * mm, 9 * mm, NOT_OFFICIAL)
        self.drawRightString(width - 16 * mm, 9 * mm, f'Page {self._pageNumber} of {total}')
        if self._watermark:
            self.setFillColor(ALERT_LINE)
            self.setFillAlpha(0.15)
            self.translate(width / 2, height / 2)
            self.rotate(54)
            self.setFont('Helvetica-Bold', 33)
            self.drawCentredString(0, 0, self._watermark)
        self.restoreState()

def dossier_reference(evaluation: Dict) -> str:
    first, last = window_dates(evaluation)
    return f"DOS-{evaluation['station']['station_id']}-{first.replace('-', '')}-{last.replace('-', '')}-{evaluation['fingerprint'][:8]}"

def _story(evaluation: Dict, summary: Dict, reference: str) -> List:
    styles = _styles()
    station = evaluation['station']
    synthetic = evaluation['provenance'] == 'synthetic'
    first, last = window_dates(evaluation)
    story: List = [_p(DOSSIER_TITLE, styles['title']), _p("Noise and air quality exceedance report for the civic grievance channel (BBMP's functions now sit with the Greater Bengaluru Authority).", styles['muted']), Spacer(1, 6)]
    if synthetic:
        banner = Table([[_p(SAMPLE_NOTICE, styles['alert'])]], colWidths=[CONTENT_WIDTH])
        banner.setStyle(TableStyle([('BOX', (0, 0), (-1, -1), 1.4, ALERT_LINE), ('BACKGROUND', (0, 0), (-1, -1), ALERT_FILL), ('TOPPADDING', (0, 0), (-1, -1), 6), ('BOTTOMPADDING', (0, 0), (-1, -1), 7)]))
        story += [banner, Spacer(1, 6)]
    source = 'Synthetic sample logs shipped with this project' if synthetic else 'Files uploaded by the user; not independently verified'
    files = evaluation['source_files']
    shown = ', '.join(files[:4]) + (f' and {len(files) - 4} more' if len(files) > 4 else '')
    metadata = [('Dossier reference', reference), ('Generated (IST)', datetime.now(IST).strftime('%d %b %Y %H:%M')), ('BBMP Ward No. & Name', f"Ward {station['ward_no']} - {station['ward_name']} (legacy BBMP 198-ward list)"), ('KSPCB Station ID', f"{station['station_id']} (project reference, not an official KSPCB code)"), ('Monitoring point', station['name']), ('Monitoring coverage', station['coverage_note'] or 'Not recorded'), ('Noise zone applied', f"{engine.ZONE_LABELS[station['zone']].capitalize()}: {evaluation['limits']['day']:g} dB(A) day / {evaluation['limits']['night']:g} dB(A) night"), ('Data period', f"{fmt_date(first)} to {fmt_date(last)}, {plural(evaluation['window']['hours_with_data'], 'hour')} with readings"), ('Data source', f'{source}: {shown}'), ('Data fingerprint', f"SHA-256 {evaluation['fingerprint']}")]
    meta_table = Table([[_p(k, styles['cellbold']), _p(v, styles['cell'])] for k, v in metadata], colWidths=[38 * mm, CONTENT_WIDTH - 38 * mm])
    meta_table.setStyle(TableStyle([('LINEBELOW', (0, 0), (-1, -1), 0.4, RULE_LINE), ('BACKGROUND', (0, 0), (0, -1), SOFT_FILL), ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 3)]))
    story.append(meta_table)
    story.append(_p('Statutory rule violated (as indicated by these readings)', styles['h2']))
    rules = statutory_rules(evaluation)
    if rules:
        story += [_p(rule, styles['bullet'], bulletText='•') for rule in rules]
    else:
        story.append(_p('No statutory exceedance was found in this data.', styles['body']))
    heading = 'Resident complaint in plain language' if summary['has_breach'] else 'Findings in plain language'
    story.append(_p(heading, styles['h2']))
    story.append(_p(summary['headline'], styles['alert']))
    story.append(Spacer(1, 3))
    story += [_p(point, styles['bullet'], bulletText='•') for point in summary['facts' if summary['has_breach'] else 'points'] if point != summary['headline']]
    if summary['requests']:
        story.append(Spacer(1, 4))
        story.append(_p('We request the authority to:', styles['body']))
        story += [_p(text, styles['bullet'], bulletText=f'{i}.') for i, text in enumerate(summary['requests'], start=1)]
    else:
        story.append(_p('No action is requested on the basis of this data.', styles['body']))
    story.append(KeepTogether([_p('Summary metrics', styles['h2']), _metrics_box(evaluation, styles)]))
    story.append(CondPageBreak(45 * mm))
    story.append(_p('Top breach timestamps (largest excess first)', styles['h2']))
    top = evaluation['top_breaches']
    if top:
        rows: List[List[object]] = [['#', 'Date', 'Hour (IST)', 'Period', 'Recorded', 'Limit', 'Excess', '10 dB+']]
        highlighted = []
        for index, item in enumerate(top, start=1):
            start = datetime.fromisoformat(item['ts'])
            rows.append([index, fmt_date(item['ts']), f'{start:%H:%M}-{start + timedelta(hours=1):%H:%M}', item['period'].capitalize(), f"{item['noise']:.1f} dB", f"{item['limit']:g} dB", f"+{item['margin']:.1f} dB", 'Yes' if item['rule7'] else 'No'])
            if item['rule7']:
                highlighted.append(index)
        widths = [8 * mm, 26 * mm, 25 * mm, 18 * mm, 28 * mm, 21 * mm, 24 * mm]
        widths.append(CONTENT_WIDTH - sum(widths))
        story.append(_data_table(rows, widths, styles, highlighted))
        total = evaluation['noise']['breach_hours']
        story.append(_p(f"Showing {len(top)} of {plural(total, 'breach hour')}.", styles['muted']))
    else:
        story.append(_p('No hourly noise breaches in this data.', styles['body']))
    if evaluation['episodes']:
        episodes = sorted(evaluation['episodes'], key=lambda e: (-e['hours'], -e['max_margin_db'], e['start']))[:10]
        rows = [['Start (IST)', 'End (IST)', 'Hours', 'Period', 'Leq', 'Peak', 'Max excess']]
        rows += [[fmt_moment(e['start']), fmt_moment(e['end']), e['hours'], e['period'].capitalize(), f"{e['leq_db']:.1f} dB", f"{e['peak_db']:.1f} dB", f"+{e['max_margin_db']:.1f} dB"] for e in episodes]
        widths = [33 * mm, 33 * mm, 13 * mm, 18 * mm, 24 * mm, 24 * mm]
        widths.append(CONTENT_WIDTH - sum(widths))
        story.append(CondPageBreak(40 * mm))
        story.append(_p(f'Sustained breaches ({engine.SUSTAINED_MIN_HOURS} or more consecutive hours)', styles['h2']))
        story.append(_data_table(rows, widths, styles))
        total_text = plural(len(evaluation['episodes']), 'sustained episode')
        story.append(_p(f'Showing {len(episodes)} of {total_text}.', styles['muted']))
    dates = sorted({d['date'] for p in evaluation['pm'].values() for d in p['days']})
    if dates:
        lookup = {p: {d['date']: d for d in evaluation['pm'][p]['days']} for p in evaluation['pm']}
        shown_dates = dates[-31:]
        rows = [['Date', f'PM2.5 ({UNIT})', 'Result', f'PM10 ({UNIT})', 'Result']]
        highlighted = []
        for index, day in enumerate(shown_dates, start=1):
            row: List[object] = [fmt_date(day)]
            for pollutant in ('pm25', 'pm10'):
                item = lookup[pollutant].get(day)
                if item is None:
                    row += ['-', 'No data']
                    continue
                if not item['valid']:
                    result = f"Insufficient ({item['hours']} h)"
                elif item['exceeds']:
                    result = f"Over by {item['margin']:.1f}"
                    highlighted.append(index)
                else:
                    result = 'Within limit'
                row += [f"{item['mean']:.1f}", result]
            rows.append(row)
        widths = [32 * mm, 32 * mm, 40 * mm, 32 * mm]
        widths.append(CONTENT_WIDTH - sum(widths))
        story.append(CondPageBreak(45 * mm))
        story.append(_p('Air quality: 24-hour means (calendar day)', styles['h2']))
        story.append(_data_table(rows, widths, styles, highlighted))
        if len(dates) > len(shown_dates):
            story.append(_p(f'Latest 31 of {len(dates)} days shown.', styles['muted']))
    story.append(CondPageBreak(60 * mm))
    story.append(_p('How to read this report', styles['h2']))
    notes = ['The legal noise standards are time-weighted averages (Leq) for the day or night. Hour-by-hour exceedances are a screening measure; the whole-day and whole-night averages are reported separately above. Hourly values are rounded to 0.1 before comparison.', f'A day or night average is judged only when at least {engine.MIN_PERIOD_COVERAGE:.0%} of its hours have data. A night is dated by the evening it began.', f'Air quality days need at least {engine.MIN_HOURS_24H} hourly readings. NAAQS compliance is formally judged over a year (24-hour values met 98% of the time, with no two consecutive days over), so the days listed are exceedance days, not an annual finding.', 'The authority that acts on a complaint will rely on its own calibrated measurements. Attach the original data export from the monitoring agency.']
    if station['zone'] == 'silent':
        notes.insert(0, 'Silence-zone limits apply only where the State Government has notified the area (Rule 3(5)). Confirm that this location is notified before submitting.')
    story += [_p(note, styles['bullet'], bulletText='•') for note in notes]
    signature = Table([[_p(label, styles['cellbold']), ''] for label in ('Resident / RWA name', 'Address', 'Phone', 'Signature and date')], colWidths=[38 * mm, CONTENT_WIDTH - 38 * mm], rowHeights=[8.5 * mm] * 4)
    signature.setStyle(TableStyle([('LINEBELOW', (1, 0), (1, -1), 0.6, MUTED), ('VALIGN', (0, 0), (-1, -1), 'BOTTOM')]))
    story.append(KeepTogether([_p('Submitted by', styles['h2']), signature]))
    return story

def dossier_filename(evaluation: Dict) -> str:
    safe_id = re.sub('[^A-Za-z0-9_-]', '_', evaluation['station']['station_id'])
    first, last = window_dates(evaluation)
    suffix = '' if evaluation['provenance'] == 'synthetic' else ''
    return f'BBMP_Dossier_{safe_id}_{first}_{last}{suffix}.pdf'

def generate_dossier(evaluation: Dict, output_dir: Optional[Path]=None) -> Path:
    """Render the dossier PDF and return its path."""
    if not evaluation['window']['start']:
        raise NoDataError(f"No readings loaded for station {evaluation['station']['station_id']}")
    folder = Path(output_dir) if output_dir else config.dossier_dir()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / dossier_filename(evaluation)
    reference = dossier_reference(evaluation)
    summary = plain_language_summary(evaluation)
    handle, temp_name = tempfile.mkstemp(suffix='.pdf.tmp', dir=str(folder))
    os.close(handle)
    try:
        document = SimpleDocTemplate(temp_name, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=19 * mm, bottomMargin=16 * mm, title=f"{DOSSIER_TITLE} - {_printable(evaluation['station']['name'])}", author='KSPCB-to-BBMP grievance pipeline')
        document.build(_story(evaluation, summary, reference), canvasmaker=functools.partial(_DossierCanvas, watermark=WATERMARK if evaluation['provenance'] == 'synthetic' else '', reference=reference))
        try:
            os.replace(temp_name, target)
        except PermissionError:
            target = target.with_name(f'{target.stem}_{datetime.now(IST):%H%M%S%f}.pdf')
            os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.remove(temp_name)
    return target
