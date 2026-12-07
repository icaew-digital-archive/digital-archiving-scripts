"""
Run set_security_tag_from_access.py, then email a report of the entities it
left unchanged because their icaew:Access is missing or unrecognised.

Every argument is passed straight to set_security_tag_from_access.py, e.g.
    python security_tags_emailer.py --preservica-folder-ref root --entity-type both --yes

Email settings come from email.env next to this script (kept off GitHub):
    EMAIL_FROM=sender@gmail.com          # the Gmail account gmail_token.json was authorised for
    EMAIL_TO=you@example.com
    EMAIL_CC=a@example.com,b@example.com # optional
    GMAIL_TOKEN=/root/sitemap-monitor/gmail_token.json   # optional; this is the default

Mail goes through the Gmail API over HTTPS (DigitalOcean blocks SMTP ports), as
in sitemap tools/python_emailer.py. The script's full output is also printed, so
cron.log keeps it.
"""

import base64
import csv
import glob
import html
import json
import os
import subprocess
import sys
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests
from dotenv import dotenv_values

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, 'set_security_tag_from_access.py')
REPORT_GLOB = 'security_tag_not_set_*.csv'
MAX_ROWS_IN_BODY = 200  # the full list is always attached
SUMMARY_MARKERS = ('need a security tag update', 'Skipped (already correct)', 'NOT CHANGED:',
                   'Security tag updates initiated', 'Errors reading metadata', 'Dry run',
                   'Excluded folders skipped', 'not found under the starting folder',
                   'No security tag updates required')


def get_access_token(token_path):
    with open(token_path) as f:
        token = json.load(f)
    response = requests.post('https://oauth2.googleapis.com/token', data={
        'client_id': token['client_id'],
        'client_secret': token['client_secret'],
        'refresh_token': token['refresh_token'],
        'grant_type': 'refresh_token',
    }, timeout=30)
    response.raise_for_status()
    return response.json()['access_token']


def send_email(settings, subject, body, attachment=None, html_body=None):
    msg = MIMEMultipart('mixed')
    msg['From'] = settings['EMAIL_FROM']
    msg['To'] = settings['EMAIL_TO']
    cc = [a.strip() for a in (settings.get('EMAIL_CC') or '').split(',') if a.strip()]
    if cc:
        msg['Cc'] = ', '.join(cc)
    msg['Subject'] = subject
    if html_body:
        # Plain and HTML versions of the same content; mail apps show the HTML one
        alternative = MIMEMultipart('alternative')
        alternative.attach(MIMEText(body, 'plain', 'utf-8'))
        alternative.attach(MIMEText(html_body, 'html', 'utf-8'))
        msg.attach(alternative)
    else:
        msg.attach(MIMEText(body, 'plain', 'utf-8'))
    if attachment:
        with open(attachment, 'rb') as f:
            part = MIMEApplication(f.read(), Name=os.path.basename(attachment))
        part['Content-Disposition'] = f'attachment; filename="{os.path.basename(attachment)}"'
        msg.attach(part)
    token_path = settings.get('GMAIL_TOKEN') or '/root/sitemap-monitor/gmail_token.json'
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    response = requests.post(
        'https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
        headers={'Authorization': f'Bearer {get_access_token(token_path)}'},
        json={'raw': raw},
        timeout=60,
    )
    response.raise_for_status()


def build_email(returncode, output, report):
    """Return (subject, plain-text body, HTML body)."""
    summary = [line.strip() for line in output.splitlines()
               if any(m in line for m in SUMMARY_MARKERS)]
    rows = []
    if report:
        with open(report, newline='', encoding='utf-8') as f:
            rows = list(csv.DictReader(f))

    failed = returncode != 0
    if failed:
        subject = 'Preservica security tags: run FAILED'
    elif rows:
        subject = f'Preservica security tags: {len(rows)} item(s) with missing or unrecognised icaew:Access'
    else:
        subject = 'Preservica security tags: no items with missing icaew:Access'
    shown = rows[:MAX_ROWS_IN_BODY]
    more = len(rows) - len(shown)

    def reason(r):
        return f"{r['reason']} '{r['icaew:Access']}'" if r['icaew:Access'] else r['reason']

    # Plain text: one item per line, short enough not to wrap (full details in the CSV)
    text = []
    if failed:
        text += [f'set_security_tag_from_access.py exited with code {returncode}.', '',
                 'Last lines of output:', *output.splitlines()[-40:], '']
    text += ['Summary:', *(f'  {s}' for s in summary), '']
    if rows:
        text += [f'{len(rows)} item(s) left unchanged because icaew:Access is missing or unrecognised:', '']
        text += [f"- {r['title']} ({r['entity_type'].lower()}, {r['reference']})" for r in shown]
        if more:
            text.append(f'... and {more} more: see the attached CSV.')
        text += ['', f'Full list attached: {os.path.basename(report)}']
    elif not failed:
        text.append('Every item checked has a recognised icaew:Access value.')

    # HTML: a table, one row per item
    e = html.escape
    cell = 'style="padding:4px 10px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top"'
    parts = ['<div style="font-family:Arial,sans-serif;font-size:14px">']
    if failed:
        parts.append(f'<p><b>set_security_tag_from_access.py exited with code {returncode}.</b></p>'
                     f'<pre style="font-size:12px">{e(chr(10).join(output.splitlines()[-40:]))}</pre>')
    if summary:
        parts.append('<p><b>Summary</b><br>' + '<br>'.join(e(s) for s in summary) + '</p>')
    if rows:
        parts.append(f'<p>{len(rows)} item(s) were left unchanged because <code>icaew:Access</code> is missing '
                     'or unrecognised. Add or correct the value and the next run will set their security tag.</p>')
        head = ''.join(f'<th {cell}>{h}</th>' for h in ('Title', 'Type', 'Current tag', 'Reason', 'Reference'))
        body_rows = ''.join(
            f"<tr><td {cell}>{e(r['title'])}</td><td {cell}>{e(r['entity_type'].title())}</td>"
            f"<td {cell}>{e(r['current_security_tag'] or '-')}</td><td {cell}>{e(reason(r))}</td>"
            f"<td {cell}><code>{e(r['reference'])}</code></td></tr>" for r in shown)
        parts.append(f'<table style="border-collapse:collapse"><tr>{head}</tr>{body_rows}</table>')
        if more:
            parts.append(f'<p>... and {more} more: see the attached CSV.</p>')
        parts.append(f'<p>Full list attached: {e(os.path.basename(report))}</p>')
    elif not failed:
        parts.append('<p>Every item checked has a recognised <code>icaew:Access</code> value.</p>')
    parts.append('</div>')
    return subject, '\n'.join(text), ''.join(parts)


def main():
    settings = dotenv_values(os.path.join(HERE, 'email.env'))
    missing = [k for k in ('EMAIL_FROM', 'EMAIL_TO') if not settings.get(k)]
    if missing:
        sys.exit(f"email.env is missing {', '.join(missing)}")

    before = set(glob.glob(os.path.join(HERE, REPORT_GLOB)))
    result = subprocess.run([sys.executable, SCRIPT] + sys.argv[1:], cwd=HERE,
                            capture_output=True, text=True, stdin=subprocess.DEVNULL)
    output = result.stdout + ('\n' + result.stderr if result.stderr else '')
    print(output)
    new_reports = sorted(set(glob.glob(os.path.join(HERE, REPORT_GLOB))) - before)
    report = new_reports[-1] if new_reports else None

    subject, body, html_body = build_email(result.returncode, output, report)
    try:
        send_email(settings, subject, body, report, html_body)
        print(f'Email sent: {subject}')
    except Exception as e:
        print(f'Failed to send email: {e}')
        sys.exit(1)


if __name__ == '__main__':
    main()
