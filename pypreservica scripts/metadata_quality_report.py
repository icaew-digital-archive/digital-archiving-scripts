#!/usr/bin/env python3
"""
Weekly metadata quality report for Preservica, emailed with charts and a spreadsheet.

Reads every entity's metadata from Preservica's search index (about 60 requests for
the whole repository; see a_get_metadata.py --quick), runs rule-based checks (no AI),
and emails:
  - a summary of every check's count, with the change since the last report
  - charts (QA progress, issues, gaps by area, content types, dates, access)
  - the likely errors, listed in the email
  - a spreadsheet with one tab per check (every item, with its path)

Each run saves its counts to report_history.csv and the items it flagged to
report_last.json (next to this script), so the next report can show what changed.

Usage:
    python metadata_quality_report.py --exclude-folders 871eb1fb-e562-4c68-95fa-a04228ba74d0
    python metadata_quality_report.py --exclude-folders ... --no-email --out-dir reports

Settings: Preservica credentials in .env; email settings in email.env (as for
security_tags_emailer.py).
"""

import argparse
import base64
import collections
import csv
import datetime
import io
import json
import os
import re
import sys
import time
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402
import requests  # noqa: E402
from dotenv import dotenv_values  # noqa: E402
from openpyxl import Workbook  # noqa: E402
from openpyxl.styles import Font  # noqa: E402
from pyPreservica import ContentAPI  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(HERE, 'report_history.csv')
LAST_FILE = os.path.join(HERE, 'report_last.json')

PAGE_SIZE = 1000
PAUSE = 0.25
DC = ['title', 'creator', 'subject', 'description', 'publisher', 'contributor', 'date',
      'type', 'format', 'identifier', 'source', 'language', 'relation', 'coverage']
ICAEW = ['ContentType', 'InternalReference', 'Notes', 'QA', 'Access', 'CompleteCollection']
VALID_ACCESS = {'open', 'public', 'member', 'closed'}
SIGNED_OFF = re.compile(r'\b(NK|CM|MEP)\b')
DETAIL_HEADINGS = {'Preservica title and dc:title differ': 'dc:title',
                   'Missing icaew:Access': 'Security tag', 'Stray spaces in title': 'Title as stored'}
MAX_LISTED = 40  # items per check listed in the email body (all are in the spreadsheet)

# Chart styling (light: email clients show these as images)
SURFACE, INK, INK2, MUTED, GRID, AXIS = '#fcfcfb', '#0b0b0b', '#52514e', '#898781', '#e1e0d9', '#c3c2b7'
BLUE = '#2a78d6'
SEQ = ['#f0efec', '#cde2fb', '#9ec5f4', '#6da7ec', '#3987e5', '#256abf', '#184f95', '#0d366b']
GOOD, WARNING, SERIOUS = '#0ca30c', '#fab219', '#ec835a'

VIDEO_FORMATS = {'mp4', 'mov', 'avi', 'wmv', 'mkv', 'webm', 'm4v', 'mpg', 'mpeg'}


# ── Reading the index ─────────────────────────────────────────────────────────

def search(content, fields, metadata):
    """Yield (document type, reference, {field: value}) for every hit, 1,000 per request."""
    query = json.dumps({"q": "*", "fields": fields,
                        "sort": [{"sortFields": ["xip.created"], "sortOrder": "asc"}]})
    start, total, seen = 0, None, set()
    while total is None or start < total:
        time.sleep(PAUSE)
        for attempt in range(3):
            response = content.session.post(
                f'{content.protocol}://{content.server}/api/content/search',
                data={'start': str(start), 'max': str(PAGE_SIZE), 'metadata': metadata, 'q': query},
                headers={'Content-Type': 'application/x-www-form-urlencoded',
                         'Preservica-Access-Token': content.token},
                timeout=120)
            if response.status_code == 401:
                content.token = content.__token__()
                continue
            if response.status_code == 200:
                break
            time.sleep(10 * (attempt + 1))
        else:
            raise RuntimeError(f"Search failed at {start} (HTTP {response.status_code}): {response.text[:200]}")
        value = response.json()['value']
        total = int(value['totalHits'])
        if not value['objectIds']:
            break
        for object_id, values in zip(value['objectIds'], value['metadata']):
            doc_type, ref = object_id.split('|', 1)
            if ref not in seen:
                seen.add(ref)
                yield doc_type.split(':')[-1], ref, {v['name']: v.get('value') for v in values}
        start += len(value['objectIds'])


def as_list(value, date=False):
    if value is None:
        return []
    out = []
    for v in (value if isinstance(value, list) else [value]):
        if date and isinstance(v, (int, float)):
            v = datetime.datetime.fromtimestamp(v / 1000, datetime.timezone.utc).strftime('%Y-%m-%d')
        if v is not None and str(v).strip():
            out.append(str(v))
    return out


def load_entities(content, exclude):
    """Every entity outside the excluded folders, as dicts of metadata lists."""
    titles = {}
    for _, ref, m in search(content, [{"name": "xip.document_type", "values": ["SO"]}], ['xip.title']):
        titles[ref] = (as_list(m.get('xip.title')) or [ref])[0]
    metadata = (['xip.title', 'xip.security_descriptor', 'xip.parent_hierarchy', 'xip.created']
                + [f'oai_dc.{f}' for f in DC] + [f'icaew.{f}' for f in ICAEW])
    entities = []
    for doc_type, ref, m in search(content, [], metadata):
        if doc_type not in ('IO', 'SO'):
            continue
        chain = ' '.join(as_list(m.get('xip.parent_hierarchy'))).split()
        if exclude & (set(chain) | {ref}):
            continue
        ancestors = chain[1:] if chain[:1] == [ref] else chain
        title = (as_list(m.get('xip.title')) or [''])[0]
        folder_path = '/'.join(titles.get(r, r) for r in reversed(ancestors))
        e = {'ref': ref, 'kind': 'Asset' if doc_type == 'IO' else 'Folder', 'title': title,
             'folder': folder_path, 'area': folder_path.split('/')[0] if folder_path else '(top level)',
             'tag': (as_list(m.get('xip.security_descriptor')) or [''])[0],
             'created': (as_list(m.get('xip.created'), date=True) or [''])[0]}
        for f in DC:
            e[f'dc:{f}'] = as_list(m.get(f'oai_dc.{f}'), date=(f == 'date'))
        for f in ICAEW:
            e[f'icaew:{f}'] = as_list(m.get(f'icaew.{f}'))
        entities.append(e)
    return entities


# ── Checks ────────────────────────────────────────────────────────────────────

def first(e, key):
    return (e.get(key) or [''])[0]


def words(text):
    return re.sub(r'\W', '', text or '').lower()


def run_checks(entities):
    """Return [(group, name, description, [(entity, detail)])] in report order."""
    assets = [e for e in entities if e['kind'] == 'Asset']
    with_dc = [e for e in assets if any(e[f'dc:{f}'] for f in DC)]
    has_dc = {e['ref'] for e in with_dc}
    checks = []

    def add(group, name, description, items):
        checks.append((group, name, description, items))

    # Likely errors
    add('error', 'Missing icaew:Access', 'No Access value, so the weekly security run leaves the tag unchanged',
        [(e, e['tag'] or '-') for e in entities if not e['icaew:Access']])
    add('error', 'More than one icaew:Access', 'Access given twice (duplicate element or fragment)',
        [(e, ', '.join(e['icaew:Access'])) for e in entities if len(e['icaew:Access']) > 1])
    add('error', 'Access is not a security tag', 'Access value is not open, public, member or closed',
        [(e, ', '.join(e['icaew:Access'])) for e in entities
         if e['icaew:Access'] and any(a.lower() not in VALID_ACCESS for a in e['icaew:Access'])])
    add('error', 'Security tag differs from Access', 'Will be corrected by the next weekly security run',
        [(e, f"tag {e['tag']}, Access {e['icaew:Access'][0]}") for e in entities
         if len(e['icaew:Access']) == 1 and e['icaew:Access'][0].lower() in VALID_ACCESS
         and e['tag'] != e['icaew:Access'][0].lower()])
    add('error', 'Preservica title and dc:title differ', 'Different words, not just spacing or punctuation',
        [(e, first(e, 'dc:title')) for e in with_dc
         if e['dc:title'] and words(e['title']) != words(first(e, 'dc:title'))])
    add('error', 'Stray spaces in title', 'Leading, trailing or double spaces',
        [(e, repr(e['title'])) for e in entities if re.search(r'^\s|\s$|\s\s', e['title'])])
    add('error', 'Type and format disagree', 'e.g. Moving Image with an audio or text format',
        [(e, f"{first(e, 'dc:type')} / {first(e, 'dc:format')}") for e in with_dc
         if (first(e, 'dc:type') == 'Moving Image' and first(e, 'dc:format').lower() not in VIDEO_FORMATS | {''})
         or (first(e, 'dc:type') == 'Text' and first(e, 'dc:format').lower() in VIDEO_FORMATS | {'jpg', 'jpeg', 'png', 'tif', 'tiff', 'mp3', 'm4a', 'wav'})])
    add('error', 'Asset with no Dublin Core', 'No DC metadata at all',
        [(e, '') for e in assets if e['ref'] not in has_dc])

    # Gaps
    for field, label in (('dc:title', 'title'), ('dc:date', 'date'), ('dc:type', 'type'),
                         ('dc:description', 'description'), ('dc:subject', 'subject'),
                         ('dc:creator', 'creator')):
        add('gap', f'No {field}', f'Assets that have Dublin Core but no {label}',
            [(e, '') for e in with_dc if not e[field]])
    add('gap', 'No icaew:ContentType', 'Assets with no content type, or "No content type"',
        [(e, first(e, 'icaew:ContentType')) for e in assets
         if not e['icaew:ContentType'] or first(e, 'icaew:ContentType') == 'No content type'])

    # For review
    add('review', 'AI metadata not yet checked', 'icaew:QA says AI, with no reviewer initials',
        [(e, first(e, 'icaew:QA')) for e in assets
         if first(e, 'icaew:QA') and 'AI' in first(e, 'icaew:QA') and not SIGNED_OFF.search(first(e, 'icaew:QA'))])
    add('review', 'No icaew:QA', 'No QA value at all',
        [(e, '') for e in assets if not e['icaew:QA']])
    return checks


# ── Charts ────────────────────────────────────────────────────────────────────

def style(ax, grid_axis='x'):
    ax.set_facecolor(SURFACE)
    for side in ('top', 'right', 'left'):
        ax.spines[side].set_visible(False)
    ax.spines['bottom'].set_color(AXIS)
    ax.tick_params(colors=INK2, labelsize=9, length=0)
    if grid_axis:
        ax.grid(axis=grid_axis, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def figure(width, height, title, subtitle=None):
    fig, ax = plt.subplots(figsize=(width, height), dpi=150)
    fig.patch.set_facecolor(SURFACE)
    fig.text(0.01, 0.97, title, fontsize=12, fontweight='bold', color=INK, va='top')
    if subtitle:
        fig.text(0.01, 0.97 - 0.32 / height, subtitle, fontsize=9, color=INK2, va='top')
    return fig, ax


def to_png(fig, top):
    fig.subplots_adjust(top=top)
    buf = io.BytesIO()
    fig.savefig(buf, format='png', facecolor=SURFACE, bbox_inches='tight', pad_inches=0.15)
    plt.close(fig)
    return buf.getvalue()


def hbar(title, subtitle, labels, values, color=BLUE, value_fmt='{:,}', notes=None):
    """Horizontal bars, largest first, value at each bar end."""
    height = 0.9 + 0.32 * len(labels)
    fig, ax = figure(8, height, title, subtitle)
    y = range(len(labels))[::-1]
    colors = color if isinstance(color, list) else [color] * len(labels)
    ax.barh(list(y), values, color=colors, height=0.62, edgecolor=SURFACE, linewidth=1.5)
    ax.set_yticks(list(y))
    ax.set_yticklabels(labels, fontsize=9, color=INK)
    top = max(values) if values else 1
    for yi, v, i in zip(y, values, range(len(values))):
        text = value_fmt.format(v) + (f"  {notes[i]}" if notes and notes[i] else '')
        ax.text(v + top * 0.01, yi, text, va='center', fontsize=8.5, color=INK2)
    ax.set_xlim(0, top * 1.28)
    style(ax)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f'{x:,.0f}'))
    return to_png(fig, 1 - 0.75 / height)


def chart_qa(assets):
    counts = collections.Counter()
    for e in assets:
        qa = first(e, 'icaew:QA')
        if not qa:
            counts['No QA value'] += 1
        elif SIGNED_OFF.search(qa):
            counts['Signed off'] += 1
        elif 'AI' in qa:
            counts['AI, not yet checked'] += 1
        else:
            counts['Other QA value'] += 1
    order = [k for k in ('Signed off', 'AI, not yet checked', 'No QA value', 'Other QA value') if counts[k]]
    total = sum(counts.values()) or 1
    colors = {'Signed off': GOOD, 'AI, not yet checked': WARNING, 'No QA value': SERIOUS, 'Other QA value': MUTED}
    fig, ax = figure(8, 1.9, 'QA progress',
                     f"{counts['Signed off'] / total:.1%} of {total:,} assets signed off by a reviewer")
    left = 0
    for k in order:
        ax.barh([0], [counts[k]], left=left, color=colors[k], height=0.5, edgecolor=SURFACE, linewidth=2)
        left += counts[k]
    ax.set_xlim(0, total)
    ax.set_yticks([])
    style(ax, grid_axis=None)
    ax.spines['bottom'].set_visible(False)
    ax.set_xticks([])
    handles = [plt.Rectangle((0, 0), 1, 1, color=colors[k]) for k in order]
    ax.legend(handles, [f'{k}: {counts[k]:,}' for k in order], loc='upper center',
              bbox_to_anchor=(0.5, -0.05), ncol=len(order), frameon=False, fontsize=9, labelcolor=INK)
    fig.subplots_adjust(left=0.01, right=0.99)
    return to_png(fig, 0.62)


def chart_gaps_heatmap(entities):
    assets = [e for e in entities if e['kind'] == 'Asset']
    fields = [('dc:title', 'title'), ('dc:date', 'date'), ('dc:description', 'description'),
              ('dc:subject', 'subject'), ('dc:creator', 'creator'), ('icaew:ContentType', 'content type'),
              ('icaew:Access', 'Access'), ('icaew:QA', 'QA')]
    by_area = collections.defaultdict(list)
    for e in assets:
        by_area[e['area']].append(e)
    areas = sorted(by_area, key=lambda a: -len(by_area[a]))
    height = 1.3 + 0.3 * len(areas)
    fig, ax = figure(9, height, 'Missing fields by area', '% of assets in each top-level folder missing the field')
    grid = [[100 * sum(1 for e in by_area[a] if not e[f]) / len(by_area[a]) for f, _ in fields] for a in areas]
    cmap = matplotlib.colors.LinearSegmentedColormap.from_list('seq', SEQ)
    ax.imshow(grid, cmap=cmap, vmin=0, vmax=100, aspect='auto')
    for i, row in enumerate(grid):
        for j, v in enumerate(row):
            ax.text(j, i, f'{v:.0f}%' if v >= 0.5 else '·', ha='center', va='center', fontsize=8,
                    color='#ffffff' if v > 55 else INK)
    ax.set_xticks(range(len(fields)))
    ax.set_xticklabels([label for _, label in fields], fontsize=9, color=INK)
    ax.xaxis.tick_top()
    ax.set_yticks(range(len(areas)))
    ax.set_yticklabels([f"{a if len(a) <= 40 else a[:39] + '…'} ({len(by_area[a]):,})" for a in areas],
                       fontsize=8.5, color=INK)
    ax.tick_params(length=0)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_xticks([x - 0.5 for x in range(1, len(fields))], minor=True)
    ax.set_yticks([y - 0.5 for y in range(1, len(areas))], minor=True)
    ax.grid(which='minor', color=SURFACE, linewidth=2)
    ax.tick_params(which='minor', length=0)
    return to_png(fig, 1 - 1.35 / height)


def chart_decades(entities):
    counts = collections.Counter()
    for e in entities:
        d = first(e, 'dc:date')
        if e['kind'] == 'Asset' and re.match(r'\d{4}', d):
            counts[f'{d[:3]}0s'] += 1
    if not counts:
        return None
    years = [int(d[:3]) for d in counts]
    decades = [f'{y}0s' for y in range(min(years), max(years) + 1)]  # include empty decades
    fig, ax = figure(8, 3.2, 'Assets by decade', 'From dc:date')
    ax.bar(decades, [counts[d] for d in decades], color=BLUE, width=0.7, edgecolor=SURFACE, linewidth=1.5)
    for x, d in enumerate(decades):
        ax.text(x, counts[d], f'{counts[d]:,}', ha='center', va='bottom', fontsize=8, color=INK2)
    style(ax, grid_axis='y')
    ax.tick_params(axis='x', labelsize=8.5, labelcolor=INK)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f'{x:,.0f}'))
    return to_png(fig, 0.8)


def chart_trend(history):
    """Line per key measure across past reports (needs 2+ reports)."""
    if len(history) < 2:
        return None
    measures = ['Missing icaew:Access', 'Preservica title and dc:title differ', 'AI metadata not yet checked']
    fig, ax = figure(8, 3.2, 'Trend', 'Items flagged at each report')
    colors = [BLUE, '#eb6834', '#1baf7a']
    dates = [h['date'] for h in history]
    for m, c in zip(measures, colors):
        values = [int(h.get(m) or 0) for h in history]
        ax.plot(dates, values, color=c, linewidth=2, marker='o', markersize=4, label=m)
        ax.text(len(dates) - 1 + 0.08, values[-1], f'{values[-1]:,}', va='center', fontsize=8, color=INK2)
    style(ax, grid_axis='y')
    ax.tick_params(axis='x', labelsize=8, labelcolor=INK)
    ax.legend(frameon=False, fontsize=8.5, labelcolor=INK, loc='upper left', bbox_to_anchor=(0, -0.12), ncol=3)
    return to_png(fig, 0.8)


def make_charts(entities, checks, previous, history):
    assets = [e for e in entities if e['kind'] == 'Asset']
    charts = [('qa', chart_qa(assets))]
    problem = [(n, len({e['ref'] for e, _ in items})) for g, n, _, items in checks if g == 'error']
    problem = sorted([p for p in problem if p[1]], key=lambda p: -p[1])
    notes = [change_text(n, c, previous) for n, c in problem]
    charts.append(('errors', hbar('Likely errors', 'Items flagged by each check (change since last report)',
                                  [n for n, _ in problem], [c for _, c in problem], notes=notes)))
    charts.append(('gaps', chart_gaps_heatmap(entities)))
    types = collections.Counter(first(e, 'icaew:ContentType') or '(none)' for e in assets).most_common(15)
    charts.append(('types', hbar('Content types', f'Top 15 of {len(set(first(e, "icaew:ContentType") for e in assets))} values, assets',
                                 [t for t, _ in types], [n for _, n in types])))
    decades = chart_decades(entities)
    if decades:
        charts.append(('decades', decades))
    tags = collections.Counter(e['tag'] or '(none)' for e in entities).most_common()
    charts.append(('tags', hbar('Security tags', 'Assets and folders', [t for t, _ in tags], [n for _, n in tags])))
    trend = chart_trend(history)
    if trend:
        charts.append(('trend', trend))
    return charts


# ── History, spreadsheet, email ───────────────────────────────────────────────

def change_text(name, count, previous):
    if not previous or name not in previous.get('counts', {}):
        return ''
    diff = count - previous['counts'][name]
    return '(no change)' if diff == 0 else f'({diff:+,})'


def read_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def save_history(history, counts, date):
    names = list(dict.fromkeys(['date'] + [k for h in history for k in h] + list(counts)))
    rows = history + [{'date': date, **counts}]
    with open(HISTORY_FILE, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=names)
        w.writeheader()
        w.writerows(rows)


def write_workbook(path, checks, entities, counts, previous):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Summary'
    ws.append(['Group', 'Check', 'Items', 'Change', 'What it means'])
    for group, name, desc, items in checks:
        ws.append([group, name, counts[name], change_text(name, counts[name], previous).strip('()'), desc])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    used = set()
    for group, name, desc, items in checks:
        if not items:
            continue
        title = re.sub(r'[\[\]:*?/\\]', '', name)[:31]
        while title in used:
            title = title[:29] + str(len(used))
        used.add(title)
        sheet = wb.create_sheet(title)
        new = set(previous.get('items', {}).get(name, [])) if previous else None
        sheet.append(['Reference', 'Type', 'Preservica title', DETAIL_HEADINGS.get(name, 'Detail'), 'Folder',
                      'New since last report'])
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for e, detail in items:
            sheet.append([e['ref'], e['kind'], e['title'], detail, e['folder'],
                          '' if new is None else ('yes' if e['ref'] not in new else '')])
    for sheet in wb.worksheets:
        for col, width in zip('ABCDEF', (38, 8, 60, 40, 60, 12)):
            sheet.column_dimensions[col].width = width
    wb.save(path)


def build_email(entities, checks, counts, previous, charts, workbook_name):
    assets = sum(1 for e in entities if e['kind'] == 'Asset')
    folders = len(entities) - assets
    errors = sum(1 for g, n, _, _ in checks if g == 'error' and counts[n])
    date = datetime.date.today().strftime('%-d %B %Y')
    subject = f'Preservica metadata report, {date}: {errors} error check(s) with items'
    cell = 'style="padding:3px 10px;border-bottom:1px solid #e1e0d9;text-align:left;vertical-align:top"'
    num = 'style="padding:3px 10px;border-bottom:1px solid #e1e0d9;text-align:right;vertical-align:top"'
    p = ['<div style="font-family:Arial,sans-serif;font-size:14px;color:#0b0b0b;max-width:900px">',
         f'<h2 style="margin:0 0 4px">Preservica metadata report</h2>',
         f'<p style="color:#52514e;margin:0 0 16px">{date} · {assets:,} assets and {folders:,} folders checked '
         f'(Admin excluded) · from the search index, so recent edits may take a few minutes to show'
         + ('' if previous else ' · first report, so no changes shown yet') + '</p>']

    def img(key):
        return f'<p><img src="cid:{key}" style="max-width:100%;width:820px" alt="{key} chart"></p>'

    chart_keys = [k for k, _ in charts]
    p.append(img('qa'))
    titles = {'error': 'Likely errors', 'gap': 'Gaps', 'review': 'For review'}
    for group in ('error', 'gap', 'review'):
        p.append(f'<h3 style="margin:20px 0 6px">{titles[group]}</h3>')
        p.append(f'<table style="border-collapse:collapse;font-size:13px"><tr><th {cell}>Check</th>'
                 f'<th {num}>Items</th><th {num}>Change</th><th {cell}>What it means</th></tr>')
        for g, name, desc, items in checks:
            if g == group:
                p.append(f'<tr><td {cell}>{escape(name)}</td><td {num}><b>{counts[name]:,}</b></td>'
                         f'<td {num}>{escape(change_text(name, counts[name], previous).strip("()")) or "-"}</td>'
                         f'<td {cell} style="color:#52514e">{escape(desc)}</td></tr>')
        p.append('</table>')
        if group == 'error' and 'errors' in chart_keys:
            p.append(img('errors'))
        if group == 'gap':
            p.append(img('gaps'))
    for key in ('types', 'decades', 'tags', 'trend'):
        if key in chart_keys:
            p.append(img(key))
    p.append('<h3 style="margin:24px 0 6px">Likely errors: the items</h3>')
    for g, name, desc, items in checks:
        if g != 'error' or not items:
            continue
        new = set(previous.get('items', {}).get(name, [])) if previous else None
        p.append(f'<p style="margin:14px 0 4px"><b>{escape(name)}</b> ({counts[name]:,})</p>'
                 f'<table style="border-collapse:collapse;font-size:12px"><tr><th {cell}>Preservica title</th>'
                 f'<th {cell}>{escape(DETAIL_HEADINGS.get(name, "Detail"))}</th>'
                 f'<th {cell}>Folder</th><th {cell}>Reference</th></tr>')
        for e, detail in items[:MAX_LISTED]:
            flag = ' <span style="color:#d03b3b">NEW</span>' if new is not None and e['ref'] not in new else ''
            p.append(f'<tr><td {cell}>{escape(e["title"])}{flag}</td><td {cell}>{escape(detail)}</td>'
                     f'<td {cell} style="color:#52514e">{escape(e["folder"])}</td>'
                     f'<td {cell}><code>{e["ref"]}</code></td></tr>')
        p.append('</table>')
        if len(items) > MAX_LISTED:
            p.append(f'<p style="color:#52514e">... and {len(items) - MAX_LISTED:,} more in the spreadsheet.</p>')
    p.append(f'<p style="margin-top:20px">Every item for every check is in the attached spreadsheet, '
             f'{escape(workbook_name)}, one tab per check.</p></div>')
    text = [f'Preservica metadata report, {date}', f'{assets:,} assets and {folders:,} folders checked.', '']
    for g, name, desc, items in checks:
        text.append(f'{name}: {counts[name]:,} {change_text(name, counts[name], previous)}')
    text += ['', f'Charts are in the HTML version; every item is in {workbook_name}.']
    return subject, '\n'.join(text), ''.join(p)


def get_access_token(token_path):
    with open(token_path) as f:
        token = json.load(f)
    response = requests.post('https://oauth2.googleapis.com/token', data={
        'client_id': token['client_id'], 'client_secret': token['client_secret'],
        'refresh_token': token['refresh_token'], 'grant_type': 'refresh_token'}, timeout=30)
    response.raise_for_status()
    return response.json()['access_token']


def send_email(settings, subject, text, html_body, charts, attachment):
    msg = MIMEMultipart('mixed')
    msg['From'] = settings['EMAIL_FROM']
    msg['To'] = settings['EMAIL_TO']
    cc = [a.strip() for a in (settings.get('EMAIL_CC') or '').split(',') if a.strip()]
    if cc:
        msg['Cc'] = ', '.join(cc)
    msg['Subject'] = subject
    related = MIMEMultipart('related')
    alternative = MIMEMultipart('alternative')
    alternative.attach(MIMEText(text, 'plain', 'utf-8'))
    alternative.attach(MIMEText(html_body, 'html', 'utf-8'))
    related.attach(alternative)
    for key, png in charts:
        image = MIMEImage(png, 'png')
        image.add_header('Content-ID', f'<{key}>')
        image.add_header('Content-Disposition', 'inline', filename=f'{key}.png')
        related.attach(image)
    msg.attach(related)
    with open(attachment, 'rb') as f:
        part = MIMEApplication(f.read(), Name=os.path.basename(attachment))
    part['Content-Disposition'] = f'attachment; filename="{os.path.basename(attachment)}"'
    msg.attach(part)
    token_path = settings.get('GMAIL_TOKEN') or '/root/sitemap-monitor/gmail_token.json'
    response = requests.post('https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
                             headers={'Authorization': f'Bearer {get_access_token(token_path)}'},
                             json={'raw': base64.urlsafe_b64encode(msg.as_bytes()).decode()}, timeout=120)
    response.raise_for_status()


def main():
    parser = argparse.ArgumentParser(description='Weekly Preservica metadata quality report.')
    parser.add_argument('--exclude-folders', nargs='+', default=[], metavar='FOLDER_REF',
                        help='Folder references to leave out, with everything inside them')
    parser.add_argument('--out-dir', default=os.path.join(HERE, 'reports'),
                        help='Where to save the spreadsheet and charts (default: reports/)')
    parser.add_argument('--cache', help=argparse.SUPPRESS)  # testing: reuse a saved read of the index
    parser.add_argument('--no-email', action='store_true', help='Save the report but do not email it')
    parser.add_argument('--no-history', action='store_true',
                        help="Don't record this run (for test runs, so the next report compares with the last real one)")
    args = parser.parse_args()

    env = dotenv_values(os.path.join(HERE, '.env'))
    content = ContentAPI(username=env['USERNAME'], password=env['PASSWORD'],
                         tenant=env['TENANT'], server=env['SERVER'])
    if args.cache and os.path.exists(args.cache):
        with open(args.cache, encoding='utf-8') as f:
            entities = json.load(f)
    else:
        print('Reading the search index...')
        entities = load_entities(content, set(args.exclude_folders))
        if args.cache:
            with open(args.cache, 'w', encoding='utf-8') as f:
                json.dump(entities, f)
    print(f'{len(entities):,} entities')
    checks = run_checks(entities)
    counts = {name: len({e['ref'] for e, _ in items}) for _, name, _, items in checks}  # items, not values

    previous = None
    if os.path.exists(LAST_FILE):
        with open(LAST_FILE, encoding='utf-8') as f:
            previous = json.load(f)
    history = read_history()
    today = datetime.date.today().isoformat()
    charts = make_charts(entities, checks, previous,
                         history + ([] if args.no_history else [{'date': today, **counts}]))

    os.makedirs(args.out_dir, exist_ok=True)
    workbook = os.path.join(args.out_dir, f'metadata_report_{today}.xlsx')
    write_workbook(workbook, checks, entities, counts, previous)
    for key, png in charts:
        with open(os.path.join(args.out_dir, f'{today}_{key}.png'), 'wb') as f:
            f.write(png)
    subject, text, html_body = build_email(entities, checks, counts, previous, charts, os.path.basename(workbook))
    with open(os.path.join(args.out_dir, f'metadata_report_{today}.html'), 'w', encoding='utf-8') as f:
        f.write(html_body)
    print(text)

    if not args.no_history:
        save_history(history, counts, today)
        with open(LAST_FILE, 'w', encoding='utf-8') as f:
            json.dump({'date': today, 'counts': counts,
                       'items': {n: sorted({e['ref'] for e, _ in items}) for _, n, _, items in checks}}, f)

    if not args.no_email:
        settings = dotenv_values(os.path.join(HERE, 'email.env'))
        if not settings.get('EMAIL_FROM') or not settings.get('EMAIL_TO'):
            sys.exit('email.env needs EMAIL_FROM and EMAIL_TO')
        send_email(settings, subject, text, html_body, charts, workbook)
        print(f'Email sent: {subject}')


if __name__ == '__main__':
    main()
