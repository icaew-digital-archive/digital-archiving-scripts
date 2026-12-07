#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Set Preservica security tags from the icaew:Access metadata field.

For every entity under a given Preservica folder, reads the icaew:Access
metadata value and sets the entity's security tag to match it (e.g. an
asset with icaew:Access "closed" gets the "closed" security tag). Only
entities whose current security tag differs from the mapped value are updated.

How it finds them: one search of Preservica's index returns the reference,
title, current security tag and icaew:Access of up to 1,000 entities at a
time, so checking the whole archive (~60,000 entities) takes about 60
requests. Only entities that look like they need a change, or have a missing
or unrecognised value, are then read individually, to confirm the live values
(the index can lag a few minutes behind recent edits) before anything is
changed or reported. --full-walk instead reads every entity one by one (2-3
requests each), for use if the search index is unavailable.

The starting folder itself is included (not just its contents).

Entities whose icaew:Access is missing, empty, or doesn't match any of the
tenant's security tags (e.g. a typo) are never changed: they are listed on
screen, in the log, and in a CSV (security_tag_not_set_<timestamp>.csv) so
the value can be added or corrected.

Usage:
    set_security_tag_from_access.py --preservica-folder-ref FOLDER_REF [options]

Options:
    --preservica-folder-ref  Preservica folder reference. Enter "root" for the root folder. (required)
    --entity-type            Type of entities to process (choices: assets, folders, both) [default: assets]
    --exclude-folders        Folder references to skip, with everything inside them
    --dry-run                Report what would change without updating anything
    --yes                    Skip the confirmation prompt
    --pause                  Seconds to wait after each Preservica request [default: 0.25]
    --full-walk              Read every entity individually instead of using the search index

To go easy on Preservica (whose firewall blocked our droplet after a burst of
requests), the script waits --pause seconds after each request and stops if
MAX_CONSECUTIVE_ERRORS requests fail in a row, e.g. because access is blocked,
rather than carrying on with thousands of refused requests.
"""

import argparse
import csv
import logging
import os
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime

from dotenv import load_dotenv
import json

from pyPreservica import ContentAPI, EntityAPI

ICAEW_SCHEMA = 'https://www.icaew.com/metadata/'
DEFAULT_PAUSE = 0.25          # seconds after each Preservica request
MAX_CONSECUTIVE_ERRORS = 20   # stop the run after this many failures in a row
PAUSE = DEFAULT_PAUSE         # set from --pause in main()
SEARCH_PAGE_SIZE = 1000       # entities per search request
SEARCH_RETRIES = 3            # attempts per search page before giving up
SEARCH_FIELDS = ['xip.document_type', 'xip.title', 'xip.security_descriptor', 'icaew.Access',
                 'xip.parent_hierarchy']
ENTITY_TYPES = {'IO': 'EntityType.ASSET', 'SO': 'EntityType.FOLDER'}

log_file = 'security_tag_update_log.txt'
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.FileHandler(log_file), logging.StreamHandler()]
)
logger = logging.getLogger(__name__)


def load_env_variables():
    load_dotenv(override=True)
    username = os.getenv('USERNAME')
    password = os.getenv('PASSWORD')
    tenant = os.getenv('TENANT')
    server = os.getenv('SERVER')
    if not all([username, password, tenant, server]):
        logger.error("One or more environment variables are missing. Please check the .env file.")
        exit(1)
    return username, password, tenant, server


def parse_arguments():
    parser = argparse.ArgumentParser(
        description="Set Preservica security tags from the icaew:Access metadata field.")
    parser.add_argument('--preservica-folder-ref', required=True,
                        help='Preservica folder reference. Enter "root" for the root folder.')
    parser.add_argument('--entity-type', default='assets', choices=['assets', 'folders', 'both'],
                        help='Type of entities to process [default: assets]')
    parser.add_argument('--exclude-folders', nargs='+', default=[], metavar='FOLDER_REF',
                        help='Folder references to skip, together with everything inside them')
    parser.add_argument('--dry-run', action='store_true',
                        help='Report what would change without updating anything')
    parser.add_argument('--yes', action='store_true',
                        help='Skip the confirmation prompt')
    parser.add_argument('--pause', type=float, default=DEFAULT_PAUSE,
                        help=f'Seconds to wait after each Preservica request [default: {DEFAULT_PAUSE}]')
    parser.add_argument('--full-walk', action='store_true',
                        help='Read every entity individually instead of using the search index (much slower)')
    args = parser.parse_args()
    if args.preservica_folder_ref == 'root':
        args.preservica_folder_ref = None
    return args


def walk(client, folder_ref, exclude, excluded_found):
    """Yield every entity below folder_ref, without entering excluded folders.

    An excluded folder is not yielded and its contents are never listed; its
    reference is added to excluded_found so the run can report it.
    """
    time.sleep(PAUSE)  # one listing per folder (plus one per extra page of results)
    for entity in client.descendants(folder_ref):
        if str(entity.entity_type) == 'EntityType.FOLDER' and entity.reference in exclude:
            excluded_found.add(entity.reference)
            continue
        yield entity
        if str(entity.entity_type) == 'EntityType.FOLDER':
            yield from walk(client, entity.reference, exclude, excluded_found)


class Item:
    """What the scan knows about one entity: enough to decide whether it needs a change."""
    def __init__(self, reference, entity_type, title, security_tag, access):
        self.reference = reference
        self.entity_type = entity_type      # 'EntityType.ASSET' or 'EntityType.FOLDER'
        self.title = title or ''
        self.security_tag = security_tag
        self.access = access                # icaew:Access text, or None if absent


def first(value):
    """Search results give each field as a list (or nothing); return its first value."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def search_page(content, folder_ref, start):
    """One search request: up to SEARCH_PAGE_SIZE entities, oldest first so the pages stay in step."""
    fields = [{"name": "xip.parent_hierarchy", "values": [folder_ref]}] if folder_ref else []
    query = {"q": "*", "fields": fields, "sort": [{"sortFields": ["xip.created"], "sortOrder": "asc"}]}
    data = {'start': str(start), 'max': str(SEARCH_PAGE_SIZE), 'metadata': SEARCH_FIELDS, 'q': json.dumps(query)}
    for attempt in range(1, SEARCH_RETRIES + 1):
        time.sleep(PAUSE)
        try:
            response = content.session.post(
                f'{content.protocol}://{content.server}/api/content/search', data=data,
                headers={'Content-Type': 'application/x-www-form-urlencoded', 'Preservica-Access-Token': content.token},
                timeout=120)
            if response.status_code == 401:
                content.token = content.__token__()  # token expired: log in again and retry
                raise RuntimeError('access token expired')
            if response.status_code != 200:
                raise RuntimeError(f'HTTP {response.status_code}: {response.text[:200]}')
            return response.json()['value']
        except Exception as e:
            if attempt == SEARCH_RETRIES:
                raise RuntimeError(f'Search failed at entity {start}: {e}') from e
            logger.warning(f'Search page at {start} failed ({e}); retrying in {10 * attempt}s')
            time.sleep(10 * attempt)


def scan_index(content, folder_ref, exclude, excluded_found):
    """Yield an Item for the starting folder and everything below it, from the search index.

    Entities inside an excluded folder are dropped using their folder path (parent_hierarchy),
    so they are never read individually.
    """
    seen = set()
    start, total = 0, None
    while total is None or start < total:
        value = search_page(content, folder_ref, start)
        total = int(value['totalHits'])
        ids = value['objectIds']
        if not ids:
            break
        for object_id, fields in zip(ids, value['metadata']):
            doc_type, reference = object_id.split('|', 1)
            doc_type = doc_type.split(':')[-1]
            if reference in seen or doc_type not in ENTITY_TYPES:
                continue
            seen.add(reference)
            meta = {f['name']: f.get('value') for f in fields}
            ancestors = set(' '.join(meta.get('xip.parent_hierarchy') or []).split())
            hit = exclude & (ancestors | {reference})
            if hit:
                excluded_found.update(hit)
                continue
            access = first(meta.get('icaew.Access'))
            yield Item(reference, ENTITY_TYPES[doc_type], first(meta.get('xip.title')),
                       first(meta.get('xip.security_descriptor')),
                       access.strip() if isinstance(access, str) else None)
        start += len(ids)
    if total is not None and len(seen) < total:
        logger.warning(f'The search reported {total} entities but returned {len(seen)}; '
                       f'run with --full-walk if anything seems missing')


def scan_full_walk(client, folder_ref, exclude, excluded_found):
    """Yield an Item for the starting folder and everything below it, reading each entity (slow)."""
    entities = list(walk(client, folder_ref, exclude, excluded_found))
    if folder_ref:
        entities.insert(0, client.folder(folder_ref))
    for entity in entities:
        yield entity  # read individually later, in check_live()


def check_live(client, entity):
    """Read an entity's current security tag and icaew:Access directly (2 requests)."""
    full_entity = fetch_full_entity(client, entity)
    return full_entity, get_icaew_access_value(client, full_entity)


def fetch_full_entity(client, entity):
    """all_metadata()/security_tag_async() both require a fully-fetched entity, not a descendants() stub."""
    time.sleep(PAUSE)
    if str(entity.entity_type) == 'EntityType.FOLDER':
        return client.folder(entity.reference)
    return client.asset(entity.reference)


def get_icaew_access_value(client, full_entity):
    """Return the text of the icaew:Access element for a fully-fetched entity, or None if absent.

    full_entity.metadata is already a {fragment_uri: schema_name} dict from the entity fetch,
    so the ICAEW fragment's URI is known without any HTTP call. This fetches only that one
    fragment's content, instead of all_metadata() which fetches every fragment in schema order
    (e.g. Dublin Core) until it reaches ICAEW.
    """
    icaew_uri = None
    for uri, schema in full_entity.metadata.items():
        if ICAEW_SCHEMA in str(schema) or 'icaew' in str(schema).lower():
            icaew_uri = uri
            break
    if not icaew_uri:
        return None
    time.sleep(PAUSE)
    icaew_xml = client.metadata(icaew_uri)
    root = ET.fromstring(icaew_xml)
    for child in root:
        if child.tag.split('}')[-1] == 'Access':
            return (child.text or '').strip()
    return None


def too_many_errors(consecutive):
    """Stop the run if Preservica has refused MAX_CONSECUTIVE_ERRORS requests in a row."""
    if consecutive >= MAX_CONSECUTIVE_ERRORS:
        logger.error(f"Stopping: {consecutive} Preservica requests failed in a row. Access may be blocked "
                     f"or Preservica may be down; nothing further was attempted.")
        sys.exit(1)


def main():
    global PAUSE
    username, password, tenant, server = load_env_variables()
    client = EntityAPI(username=username, password=password, tenant=tenant, server=server)
    args = parse_arguments()
    PAUSE = max(0.0, args.pause)

    logger.info("Fetching valid security tags for tenant")
    try:
        valid_tags = client.security_tags_base()
    except Exception as e:
        logger.warning(f"Could not retrieve tenant security tags, updates will not be validated against them: {e}")
        valid_tags = {}
    valid_tags_lower = {tag.lower(): tag for tag in valid_tags}

    exclude = {ref.strip() for ref in args.exclude_folders if ref.strip()}
    if args.preservica_folder_ref in exclude:
        logger.error("The starting folder is itself in --exclude-folders; nothing to do.")
        return
    if exclude:
        logger.info(f"Excluding {len(exclude)} folder(s) and their contents: {', '.join(sorted(exclude))}")

    where = args.preservica_folder_ref or 'root'
    if args.full_walk:
        logger.info(f"Reading every entity under folder {where} individually (--full-walk)")
    else:
        logger.info(f"Searching the index for everything under folder {where}")
    excluded_found = set()
    try:
        if args.full_walk:
            items = list(scan_full_walk(client, args.preservica_folder_ref, exclude, excluded_found))
        else:
            content = ContentAPI(username=username, password=password, tenant=tenant, server=server)
            items = list(scan_index(content, args.preservica_folder_ref, exclude, excluded_found))
    except Exception as e:
        logger.error(f"Could not list the entities to check: {e}")
        sys.exit(1)
    logger.info(f"Found {len(items)} entities")
    missing = exclude - excluded_found
    if exclude:
        logger.info(f"Excluded folders skipped: {len(excluded_found)} of {len(exclude)}")
    if missing:
        logger.warning(f"Excluded folder(s) not found under the starting folder (check the reference): "
                       f"{', '.join(sorted(missing))}")

    planned_changes = []
    not_set = []  # (entity, full_entity, reason, raw value): left unchanged and reported
    skipped_already_set = 0
    errors = 0
    consecutive_errors = 0
    scanned = 0

    def classify(access_value, current_tag):
        """Return ('ok'|'change'|'missing'|'unrecognised', mapped tag)."""
        if not access_value:
            return 'missing', None
        if valid_tags_lower and access_value.lower() not in valid_tags_lower:
            return 'unrecognised', None
        mapped = valid_tags_lower.get(access_value.lower(), access_value.lower())
        return ('ok' if current_tag == mapped else 'change'), mapped

    for entity in items:
        entity_type_str = str(entity.entity_type)
        if args.entity_type == 'assets' and entity_type_str != 'EntityType.ASSET':
            continue
        if args.entity_type == 'folders' and entity_type_str != 'EntityType.FOLDER':
            continue
        scanned += 1

        # From the index, most entities are already correct and need no further request
        if isinstance(entity, Item) and classify(entity.access, entity.security_tag)[0] == 'ok':
            skipped_already_set += 1
            continue

        # Anything else is read directly, so changes and reports use the live values
        try:
            full_entity, access_value = check_live(client, entity)
        except Exception as e:
            logger.error(f"Failed to read metadata for {entity.reference}: {e}")
            errors += 1
            consecutive_errors += 1
            too_many_errors(consecutive_errors)
            continue
        consecutive_errors = 0

        status, mapped_tag = classify(access_value, full_entity.security_tag)
        if status == 'missing':
            not_set.append((entity, full_entity, 'missing icaew:Access', ''))
            logger.warning(f"Not changed: {entity.reference} ('{full_entity.title}') has no icaew:Access value "
                           f"(security tag stays '{full_entity.security_tag}')")
        elif status == 'unrecognised':
            not_set.append((entity, full_entity, 'unrecognised icaew:Access', access_value))
            logger.warning(f"Not changed: {entity.reference} ('{full_entity.title}') has icaew:Access "
                           f"'{access_value}', which is not a security tag ({', '.join(sorted(valid_tags))}); "
                           f"security tag stays '{full_entity.security_tag}'")
        elif status == 'ok':
            skipped_already_set += 1
        else:
            planned_changes.append((entity, full_entity, full_entity.security_tag, mapped_tag, access_value))

    print(f"\n{'='*90}")
    print(f"{len(planned_changes)} entities need a security tag update (out of {scanned} scanned)")
    print(f"{'='*90}")
    if planned_changes:
        print(f"{'Reference':<38} {'Title':<30} {'Current':<10} {'New'}")
        print("-" * 90)
        for entity, full_entity, current_tag, mapped_tag, access_value in planned_changes:
            title = (full_entity.title or '')[:28]
            print(f"{entity.reference:<38} {title:<30} {current_tag or '-':<10} {mapped_tag}")
    print(f"\nSkipped (already correct): {skipped_already_set}")

    if not_set:
        report = f"security_tag_not_set_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        with open(report, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['reference', 'entity_type', 'title', 'current_security_tag', 'reason', 'icaew:Access'])
            for entity, full_entity, reason, raw in not_set:
                w.writerow([entity.reference, str(entity.entity_type).replace('EntityType.', ''),
                            full_entity.title or '', full_entity.security_tag or '', reason, raw])
        print(f"\nNOT CHANGED: {len(not_set)} entities have a missing or unrecognised icaew:Access value")
        print(f"{'Reference':<38} {'Title':<30} {'Tag':<8} {'Reason'}")
        print("-" * 90)
        for entity, full_entity, reason, raw in not_set:
            title = (full_entity.title or '')[:28]
            detail = f"{reason} '{raw}'" if raw else reason
            print(f"{entity.reference:<38} {title:<30} {full_entity.security_tag or '-':<8} {detail}")
        print(f"Listed in {report}")
        logger.info(f"{len(not_set)} entities not changed (missing or unrecognised icaew:Access); see {report}")
    if errors:
        print(f"Errors reading metadata for {errors} entities (see log)")

    if not planned_changes:
        logger.info("No security tag updates required.")
        return

    if args.dry_run:
        logger.info("Dry run: no changes were made.")
        return

    if not args.yes:
        confirmation = input(f"\nApply {len(planned_changes)} security tag update(s)? (Y/N): ").strip().lower()
        if confirmation != 'y':
            logger.info("Operation cancelled by user")
            return

    updated = 0
    failed = 0
    consecutive_errors = 0
    for i, (entity, full_entity, current_tag, mapped_tag, access_value) in enumerate(planned_changes, 1):
        try:
            time.sleep(PAUSE)
            client.security_tag_async(full_entity, mapped_tag)
            logger.info(f"[{i}/{len(planned_changes)}] Set security tag '{mapped_tag}' on {entity.reference} "
                        f"(was '{current_tag}', icaew:Access='{access_value}')")
            updated += 1
            consecutive_errors = 0
        except Exception as e:
            logger.error(f"Failed to update security tag for {entity.reference}: {e}")
            failed += 1
            consecutive_errors += 1
            too_many_errors(consecutive_errors)

    print(f"\n{'='*90}")
    print(f"Security tag updates initiated: {updated} succeeded, {failed} failed")
    print("Note: security_tag_async updates run as background jobs in Preservica; allow time for them to complete.")
    print(f"{'='*90}\n")

    if failed:
        logger.warning(f"{failed} update(s) failed. Check {log_file} for details.")


if __name__ == '__main__':
    main()
