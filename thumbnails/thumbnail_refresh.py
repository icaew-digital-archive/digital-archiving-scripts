#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Cron job: walk all Preservica folders and refresh thumbnails on any not yet processed.

Processed folder references are tracked in a plain text file (one ref per line).
Each run skips folders already in that file and processes any new ones.
Folders are found with Preservica's search index (about 1,000 per request, so
the whole repository takes a handful of requests); --full-walk instead lists
every folder's contents one by one, for use if the search index is unavailable.

For each unprocessed folder:
  1. Removes the existing thumbnail (if any)
  2. Waits 30 seconds
  3. Adds a new thumbnail
  4. Records the reference in the tracking file

Examples:
    # Normal run
    python thumbnail_refresh.py

    # Use a specific thumbnail image
    python thumbnail_refresh.py --thumbnail /path/to/image.jpg

    # Dry run — detect unprocessed folders without modifying anything
    python thumbnail_refresh.py --dry-run

    # Process a specific folder and all its descendants
    python thumbnail_refresh.py --folder "38284948-923c-4666-88a7-b60f381e2523"

    # Process the entire repository from root
    python thumbnail_refresh.py --folder root
    # Find folders by listing every folder's contents (slow; if search is unavailable)
    python thumbnail_refresh.py --full-walk
"""

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from dotenv import dotenv_values
from pyPreservica import ContentAPI, EntityAPI, Folder

SCRIPT_DIR = Path(__file__).parent
DEFAULT_TRACKING_FILE = SCRIPT_DIR / "processed_folders.txt"
DEFAULT_THUMBNAIL = SCRIPT_DIR / "folder_10x7.png"
THUMBNAIL_WAIT_SECONDS = 30  # pause between remove and add API calls
MAX_CONSECUTIVE_ERRORS = 10  # stop the run after this many failed folders in a row
SEARCH_PAGE_SIZE = 1000      # folders per search request
SEARCH_PAUSE = 0.5           # seconds between search requests

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)


def load_processed(tracking_file: Path) -> set:
    if not tracking_file.exists():
        return set()
    return {line.strip() for line in tracking_file.read_text().splitlines() if line.strip()}


def mark_processed(tracking_file: Path, reference: str):
    with open(tracking_file, 'a') as f:
        f.write(reference + '\n')


def refresh_thumbnail(client, folder, thumbnail_path: str, wait: int = THUMBNAIL_WAIT_SECONDS, dry_run: bool = False):
    logger.info(f"Processing: {folder.title} ({folder.reference})")
    if dry_run:
        logger.info(f"  [DRY RUN] Would remove thumbnail, wait {wait}s, add thumbnail")
        return

    try:
        client.remove_thumbnail(folder)
        logger.info("  Removed thumbnail")
    except Exception as e:
        logger.info(f"  No thumbnail to remove ({e})")

    logger.info(f"  Waiting {wait}s before re-adding...")
    time.sleep(wait)

    try:
        client.add_thumbnail(folder, thumbnail_path)
        logger.info("  Added thumbnail")
    except Exception as e:
        logger.error(f"  Failed to add thumbnail: {e}")
        raise


def iter_folders(client, start):
    """Yield all Folder entities under start (a Folder object, or None for repository root)."""
    if start is not None:
        yield start
    for e in client.all_descendants(start):
        if isinstance(e, Folder):
            yield e


def search_folder_refs(content, start_ref=None):
    """Return the references of all folders (under start_ref, if given) from the search index."""
    fields = [{"name": "xip.document_type", "values": ["SO"]}]
    if start_ref:
        fields.append({"name": "xip.parent_hierarchy", "values": [start_ref]})
    query = json.dumps({"q": "*", "fields": fields,
                        "sort": [{"sortFields": ["xip.created"], "sortOrder": "asc"}]})
    refs, start, total = [], 0, None
    while total is None or start < total:
        time.sleep(SEARCH_PAUSE)
        response = content.session.post(
            f'{content.protocol}://{content.server}/api/content/search',
            data={'start': str(start), 'max': str(SEARCH_PAGE_SIZE), 'metadata': ['xip.document_type'], 'q': query},
            headers={'Content-Type': 'application/x-www-form-urlencoded', 'Preservica-Access-Token': content.token},
            timeout=120)
        if response.status_code != 200:
            raise RuntimeError(f"Search failed (HTTP {response.status_code}): {response.text[:200]}")
        value = response.json()['value']
        total = int(value['totalHits'])
        ids = value['objectIds']
        if not ids:
            break
        refs += [i.split('|', 1)[1] for i in ids]
        start += len(ids)
    refs = list(dict.fromkeys(refs))  # drop any repeats, keep order
    if start_ref and start_ref not in refs:
        refs.insert(0, start_ref)
    if total is not None and len(refs) < total:
        logger.warning(f"Search reported {total} folders but returned {len(refs)}; "
                       f"use --full-walk if folders seem to be missed")
    return refs


class Ref:
    """A folder reference from search, in the shape process_entities expects."""
    def __init__(self, reference):
        self.reference = reference


def process_entities(client, entities, tracking_file, thumbnail, wait, dry_run):
    processed = load_processed(tracking_file)
    logger.info(f"Tracking file: {tracking_file} ({len(processed)} folders already processed)")

    found, skipped, errors, consecutive = 0, 0, 0, 0
    for entity in entities:
        if entity.reference in processed:
            skipped += 1
            continue
        try:
            folder = client.folder(entity.reference)
            refresh_thumbnail(client, folder, thumbnail, wait=wait, dry_run=dry_run)
            if not dry_run:
                mark_processed(tracking_file, folder.reference)
                processed.add(folder.reference)
            found += 1
            consecutive = 0
        except Exception as e:
            logger.error(f"  Failed to process {entity.reference}: {e}")
            errors += 1
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_ERRORS:
                # e.g. Preservica's firewall is refusing us: don't keep trying
                logger.error(f"Stopping: {consecutive} folders failed in a row. Access may be blocked "
                             f"or Preservica may be down.")
                break

    logger.info(f"Done — {found} processed, {skipped} skipped, {errors} errors")


def main(args):
    env = dotenv_values()
    missing = [v for v in ('USERNAME', 'PASSWORD', 'TENANT', 'SERVER') if not env.get(v)]
    if missing:
        logger.error(f"Missing variables in .env: {', '.join(missing)}")
        sys.exit(1)

    client = EntityAPI(username=env['USERNAME'], password=env['PASSWORD'],
                       tenant=env['TENANT'], server=env['SERVER'])

    start_ref = args.folder if args.folder and args.folder.lower() != 'root' else None
    if args.full_walk:
        root = client.folder(start_ref) if start_ref else None
        logger.info(f"Walking from: {root.title} ({root.reference})" if root else "Walking from repository root...")
        entities = iter_folders(client, root)
    else:
        content = ContentAPI(username=env['USERNAME'], password=env['PASSWORD'],
                             tenant=env['TENANT'], server=env['SERVER'])
        refs = search_folder_refs(content, start_ref)
        logger.info(f"Search found {len(refs)} folders under {start_ref or 'repository root'}")
        entities = [Ref(r) for r in refs]

    process_entities(
        client,
        entities,
        Path(args.tracking_file),
        args.thumbnail,
        args.wait,
        args.dry_run,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Refresh thumbnails on unprocessed Preservica folders.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)

    parser.add_argument('--thumbnail', default=str(DEFAULT_THUMBNAIL),
                        help='Path to thumbnail image (default: unnamed.jpg alongside this script)')
    parser.add_argument('--tracking-file', default=str(DEFAULT_TRACKING_FILE),
                        help='Path to processed folders tracking file (default: processed_folders.txt)')
    parser.add_argument('--folder',
                        help='Folder reference to walk (use "root" for the full repository)')
    parser.add_argument('--wait', type=int, default=THUMBNAIL_WAIT_SECONDS,
                        help=f'Seconds to wait between remove and add API calls (default: {THUMBNAIL_WAIT_SECONDS})')
    parser.add_argument('--full-walk', action='store_true',
                        help='List every folder\'s contents to find folders, instead of using search (slow)')
    parser.add_argument('--dry-run', action='store_true',
                        help='Detect unprocessed folders without modifying thumbnails')

    main(parser.parse_args())
