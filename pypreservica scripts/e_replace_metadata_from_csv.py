#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Replace Preservica metadata from a CSV file, one asset at a time.

A gentler alternative to running b_delete_metadata.py over everything and then
c_add_metadata_from_csv.py. For each row, and for each schema the CSV has
columns for (dc: -> OAI_DC, icaew: -> ICAEW):

  - no fragment yet            -> the fragment is added
  - one fragment, same values  -> left alone (nothing is written)
  - one fragment, new values   -> updated in place (never deleted first)
  - two or more fragments      -> the extra copies are removed and the one
                                  left is updated, so the asset ends with one
  - an unreadable fragment     -> deleted and added again for that asset only

An asset is never left without metadata between a delete and an add across
the whole run: each asset is finished before the next one starts.

Safety rules:
  - A schema is only touched if the CSV has columns for it. A CSV with only
    icaew: columns leaves Dublin Core alone (and the other way round).
    --only dc / --only icaew narrows it further.
  - A row with no values for a schema leaves that schema alone (it is never
    blanked).
  - Only the first row for each assetId is used (exports repeat an assetId
    once per file for emails etc.); later rows are reported and skipped.

The XML is built exactly as c_add_metadata_from_csv.py builds it.

Usage:
    python e_replace_metadata_from_csv.py --csv-file path/to/file.csv --dry-run
    python e_replace_metadata_from_csv.py --csv-file path/to/file.csv
    python e_replace_metadata_from_csv.py --csv-file file.csv --only icaew --yes
"""
import argparse
import csv
import logging
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv
from lxml import etree
from pyPreservica import EntityAPI

# Override is needed as the function will load local username instead of from the .env file
load_dotenv(override=True)
USERNAME = os.getenv('USERNAME')
PASSWORD = os.getenv('PASSWORD')
TENANT = os.getenv('TENANT')
SERVER = os.getenv('SERVER')

OAI_DC = 'http://www.openarchives.org/OAI/2.0/oai_dc/'
DC = 'http://purl.org/dc/elements/1.1/'
XSI = 'http://www.w3.org/2001/XMLSchema-instance'
ICAEW = 'https://www.icaew.com/metadata/'
XIP_V7 = 'http://preservica.com/XIP/v7.6'
HEADER_TOKEN = 'Preservica-Access-Token'

SCHEMAS = {
    'dc': {'uri': OAI_DC, 'prefix': 'dc:'},
    'icaew': {'uri': ICAEW, 'prefix': 'icaew:'},
}

csv.field_size_limit(sys.maxsize)


def setup_logging(log_dir=None):
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_dir = Path(log_dir) if log_dir else Path('.')
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f'preservica_metadata_replace_{timestamp}.log'
    fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    # The file keeps every action, not just errors, as a record of what changed
    file_handler = logging.FileHandler(log_file, encoding='utf-8')
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(console)
    root.addHandler(file_handler)
    # pyPreservica logs its own errors; keep them, but not its debug chatter
    logging.getLogger('pyPreservica').setLevel(logging.WARNING)
    return log_file


def build_dc_xml(pairs):
    """Same structure as c_add_metadata_from_csv.py."""
    root = ET.Element('oai_dc:dc', {"xmlns:oai_dc": OAI_DC, "xmlns:dc": DC, "xmlns:xsi": XSI})
    for header, value in pairs:
        ET.SubElement(root, header).text = value
    return ET.tostring(root, encoding='utf-8').decode('utf-8')


def build_icaew_xml(pairs):
    """Same structure as c_add_metadata_from_csv.py."""
    root = ET.Element('icaew:ICAEW', {"xmlns:icaew": ICAEW, "xmlns": XIP_V7})
    for header, value in pairs:
        ET.SubElement(root, header).text = value
    return ET.tostring(root, encoding='utf-8').decode('utf-8')


BUILDERS = {'dc': build_dc_xml, 'icaew': build_icaew_xml}


def values_of(xml_string):
    """The fragment's (element name, text) pairs, for comparison.

    Sorted, so a CSV whose columns are in a different order from the original
    upload (e.g. an export) does not count as a change.
    """
    root = etree.fromstring(xml_string.encode('utf-8'))
    return sorted((etree.QName(el).localname, (el.text or '').strip())
                  for el in root if isinstance(el.tag, str))


def get_entity(client, asset_id, entity_type):
    if entity_type == 'EntityType.FOLDER':
        return client.folder(asset_id)
    if entity_type == 'EntityType.ASSET':
        return client.asset(asset_id)
    try:
        return client.asset(asset_id)
    except Exception:
        return client.folder(asset_id)


def fragment_urls(entity, schema_uri):
    return [url for url, schema in (entity.metadata or {}).items() if schema == schema_uri]


def delete_fragment(client, url):
    """Delete one metadata fragment (pyPreservica only deletes all of a schema at once)."""
    response = client.session.delete(url, headers={HEADER_TOKEN: client.token})
    if response.status_code == requests.codes.unauthorized:
        client.token = client.__token__()
        response = client.session.delete(url, headers={HEADER_TOKEN: client.token})
    if response.status_code != requests.codes.no_content:
        raise RuntimeError(f"HTTP {response.status_code} deleting {url}: {response.text[:200]}")


def update_fragment(client, entity, url, schema_uri, new_xml):
    """Update one metadata fragment in place.

    Does what pyPreservica's update_metadata() does, but sends the body as
    UTF-8 bytes. update_metadata() sends a str, and with requests 2.31 the
    Content-Length is then counted in characters, not bytes: any value with a
    non-ASCII character (’, £, é...) arrives cut short and Preservica rejects
    it with HTTP 400 "error validating xml passed in body of request".
    """
    mref = url[url.rfind(f"{entity.reference}/metadata/") + len(f"{entity.reference}/metadata/"):]
    container = ET.Element('xip:MetadataContainer', {"schemaUri": schema_uri, "xmlns:xip": client.xip_ns})
    ET.SubElement(container, "xip:Ref").text = mref
    ET.SubElement(container, "xip:Entity").text = entity.reference
    content = ET.SubElement(container, "xip:Content")
    content.append(ET.fromstring(new_xml))
    body = ET.tostring(container, encoding='utf-8')  # bytes, with an XML declaration

    def put():
        headers = {HEADER_TOKEN: client.token, 'Content-Type': 'application/xml;charset=UTF-8'}
        return client.session.put(url, data=body, headers=headers)

    response = put()
    if response.status_code == requests.codes.unauthorized:
        client.token = client.__token__()
        response = put()
    if response.status_code != requests.codes.ok:
        raise RuntimeError(f"HTTP {response.status_code} updating {url}: {response.text[:300]}")


def replace_schema(client, entity, key, new_xml, dry_run):
    """Bring one schema on one entity in line with new_xml. Returns an outcome word."""
    schema_uri = SCHEMAS[key]['uri']
    urls = fragment_urls(entity, schema_uri)

    if not urls:
        if not dry_run:
            client.add_metadata(entity, schema_uri, new_xml)
        return 'added'

    if len(urls) == 1:
        try:
            current = client.metadata(urls[0])
            if values_of(current) == values_of(new_xml):
                return 'unchanged'
        except Exception as e:
            # Unreadable fragment (e.g. HTTP 422 "Error marshalling metadata"):
            # replace it for this entity only
            logging.warning(f"  {key}: existing fragment unreadable ({e}); deleting and adding again")
            if not dry_run:
                delete_fragment(client, urls[0])
                client.add_metadata(get_entity(client, entity.reference, str(entity.entity_type)),
                                    schema_uri, new_xml)
            return 'rebuilt'
        if not dry_run:
            update_fragment(client, entity, urls[0], schema_uri, new_xml)
        return 'updated'

    # Duplicates: keep the first fragment, remove the rest, then update it
    if not dry_run:
        for url in urls[1:]:
            delete_fragment(client, url)
        update_fragment(client, entity, urls[0], schema_uri, new_xml)
    return f'deduplicated ({len(urls)} -> 1)'


def read_rows(csv_file, only):
    with open(csv_file, encoding='utf-8-sig', newline='') as f:
        reader = csv.reader(f)
        headers = next(reader)
        if 'assetId' not in headers:
            raise ValueError("The CSV file must contain an assetId column")
        id_col = headers.index('assetId')
        type_col = headers.index('entity.entity_type') if 'entity.entity_type' in headers else None
        keys = [k for k, s in SCHEMAS.items()
                if any(h.startswith(s['prefix']) for h in headers) and (not only or k == only)]
        if not keys:
            raise ValueError("No dc: or icaew: columns to write (check --only)")

        rows, seen, repeats = [], set(), 0
        for row in reader:
            asset_id = row[id_col].strip() if id_col < len(row) else ''
            if not asset_id:
                continue
            if asset_id in seen:
                repeats += 1
                continue
            seen.add(asset_id)
            entity_type = row[type_col] if type_col is not None and type_col < len(row) else ''
            per_schema = {}
            for key in keys:
                prefix = SCHEMAS[key]['prefix']
                pairs = [(h, v) for h, v in zip(headers, row) if h.startswith(prefix) and v.strip()]
                if pairs:
                    per_schema[key] = pairs
            rows.append((asset_id, entity_type, per_schema))
    return rows, keys, repeats


def main():
    parser = argparse.ArgumentParser(
        description='Replace Preservica metadata from a CSV, asset by asset (update in place, add if missing).')
    parser.add_argument('--csv-file', required=True, help='CSV with an assetId column and dc:/icaew: columns')
    parser.add_argument('--only', choices=['dc', 'icaew'], help='Only replace this schema')
    parser.add_argument('--dry-run', action='store_true',
                        help='Read from Preservica and report what would change, without writing')
    parser.add_argument('--start-at', type=int, default=1,
                        help='Row number to start from (to resume an interrupted run)')
    parser.add_argument('--ids-file',
                        help='Text file of asset IDs (one per line): only these rows are processed, '
                             'e.g. the *_failed.txt file a previous run wrote')
    parser.add_argument('--log-dir', help='Directory for the log file (default: current directory)')
    parser.add_argument('--yes', action='store_true', help='Skip the confirmation prompt')
    args = parser.parse_args()

    log_file = setup_logging(args.log_dir)
    missing = [v for v in ['USERNAME', 'PASSWORD', 'TENANT', 'SERVER'] if not os.getenv(v)]
    if missing:
        logging.error(f"Missing required environment variables: {', '.join(missing)}")
        return 1

    rows, keys, repeats = read_rows(args.csv_file, args.only)
    if args.ids_file:
        with open(args.ids_file, encoding='utf-8') as f:
            wanted = {line.strip() for line in f if line.strip()}
        rows = [r for r in rows if r[0] in wanted]
        logging.info(f"--ids-file: {len(rows)} of {len(wanted)} listed IDs found in the CSV")
    total = len(rows)
    logging.info(f"Log file: {log_file}")
    logging.info(f"{total} entities in {args.csv_file}; schemas: {', '.join(keys)}"
                 + (f"; {repeats} repeated assetId rows skipped" if repeats else ""))
    if args.dry_run:
        logging.info("DRY RUN: nothing will be written to Preservica")
    elif not args.yes:
        answer = input(f"Replace {', '.join(keys)} metadata for up to {total} entities, "
                       f"starting at row {args.start_at}? (Y/N): ").strip().lower()
        if answer != 'y':
            logging.info("Cancelled")
            return 0

    client = EntityAPI(username=USERNAME, password=PASSWORD, tenant=TENANT, server=SERVER)
    counts = {}
    failed = []
    i = args.start_at
    try:
        for i, (asset_id, entity_type, per_schema) in enumerate(rows, 1):
            if i < args.start_at:
                continue
            if not per_schema:
                counts['no values'] = counts.get('no values', 0) + 1
                continue
            try:
                entity = get_entity(client, asset_id, entity_type)
            except Exception as e:
                logging.error(f"[{i}/{total}] {asset_id}: not found ({e})")
                failed.append(asset_id)
                continue
            results = []
            for key in keys:
                if key not in per_schema:
                    continue
                try:
                    new_xml = BUILDERS[key](per_schema[key])
                    outcome = replace_schema(client, entity, key, new_xml, args.dry_run)
                    # Later schemas need the entity's current fragment list
                    if outcome != 'unchanged' and not args.dry_run:
                        entity = get_entity(client, asset_id, entity_type)
                except Exception as e:
                    outcome = 'FAILED'
                    logging.error(f"[{i}/{total}] {asset_id} {key}: {e}")
                    failed.append(asset_id)
                counts[outcome.split(' ')[0]] = counts.get(outcome.split(' ')[0], 0) + 1
                results.append(f"{key} {outcome}")
            logging.info(f"[{i}/{total}] {asset_id}: {'; '.join(results)}")
    except KeyboardInterrupt:
        logging.warning(f"Interrupted. Resume with --start-at {i}")

    logging.info("Summary (per schema): " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if failed:
        failed_file = str(log_file).replace('.log', '_failed.txt')
        with open(failed_file, 'w', encoding='utf-8') as f:
            f.write('\n'.join(dict.fromkeys(failed)) + '\n')
        logging.info(f"{len(set(failed))} entities had failures. Re-run just those with: "
                     f"--ids-file {failed_file}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
