#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Set Preservica security tags from the icaew:Access metadata field.

For every entity under a given Preservica folder, reads the icaew:Access
metadata value and sets the entity's security tag to match it (e.g. an
asset with icaew:Access "closed" gets the "closed" security tag). If the
field is missing, empty, or doesn't match any of the tenant's security
tags (e.g. a typo), the entity defaults to the "open" tag. Only entities
whose current security tag differs from the mapped value are updated.

Usage:
    set_security_tag_from_access.py --preservica-folder-ref FOLDER_REF [options]

Options:
    --preservica-folder-ref  Preservica folder reference. Enter "root" for the root folder. (required)
    --entity-type            Type of entities to process (choices: assets, folders, both) [default: assets]
    --dry-run                Report what would change without updating anything
    --yes                    Skip the confirmation prompt
"""

import argparse
import logging
import os
import xml.etree.ElementTree as ET

from dotenv import load_dotenv
from pyPreservica import EntityAPI

ICAEW_SCHEMA = 'https://www.icaew.com/metadata/'
DEFAULT_TAG_WHEN_MISSING = 'open'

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
    parser.add_argument('--dry-run', action='store_true',
                        help='Report what would change without updating anything')
    parser.add_argument('--yes', action='store_true',
                        help='Skip the confirmation prompt')
    args = parser.parse_args()
    if args.preservica_folder_ref == 'root':
        args.preservica_folder_ref = None
    return args


def fetch_full_entity(client, entity):
    """all_metadata()/security_tag_async() both require a fully-fetched entity, not a descendants() stub."""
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
    icaew_xml = client.metadata(icaew_uri)
    root = ET.fromstring(icaew_xml)
    for child in root:
        if child.tag.split('}')[-1] == 'Access':
            return (child.text or '').strip()
    return None


def main():
    username, password, tenant, server = load_env_variables()
    client = EntityAPI(username=username, password=password, tenant=tenant, server=server)
    args = parse_arguments()

    logger.info("Fetching valid security tags for tenant")
    try:
        valid_tags = client.security_tags_base()
    except Exception as e:
        logger.warning(f"Could not retrieve tenant security tags, updates will not be validated against them: {e}")
        valid_tags = {}
    valid_tags_lower = {tag.lower(): tag for tag in valid_tags}

    logger.info(f"Retrieving descendants of folder: {args.preservica_folder_ref or 'root'}")
    descendants = list(client.all_descendants(args.preservica_folder_ref))
    logger.info(f"Found {len(descendants)} descendants")

    planned_changes = []
    defaulted_missing = 0
    defaulted_invalid = 0
    skipped_already_set = 0
    errors = 0

    for entity in descendants:
        entity_type_str = str(entity.entity_type)
        if args.entity_type == 'assets' and entity_type_str != 'EntityType.ASSET':
            continue
        if args.entity_type == 'folders' and entity_type_str != 'EntityType.FOLDER':
            continue

        try:
            full_entity = fetch_full_entity(client, entity)
            access_value = get_icaew_access_value(client, full_entity)
        except Exception as e:
            logger.error(f"Failed to read metadata for {entity.reference}: {e}")
            errors += 1
            continue

        raw_access_value = access_value
        default_reason = None

        if not access_value:
            default_reason = 'missing'
            logger.debug(f"No icaew:Access value for {entity.reference}, defaulting to '{DEFAULT_TAG_WHEN_MISSING}'")
        elif valid_tags_lower and access_value.lower() not in valid_tags_lower:
            default_reason = 'invalid'
            logger.warning(
                f"Entity {entity.reference} ('{full_entity.title}') has an unrecognised icaew:Access "
                f"value '{access_value}' (does not match any tenant security tag: "
                f"{', '.join(sorted(valid_tags))}). Defaulting to '{DEFAULT_TAG_WHEN_MISSING}'.")

        if default_reason:
            access_value = DEFAULT_TAG_WHEN_MISSING
            if valid_tags_lower and access_value.lower() not in valid_tags_lower:
                logger.error(
                    f"Default tag '{DEFAULT_TAG_WHEN_MISSING}' is not a valid tenant security tag; "
                    f"cannot process {entity.reference}.")
                errors += 1
                continue

        mapped_tag = valid_tags_lower.get(access_value.lower(), access_value.lower())
        if default_reason == 'missing':
            defaulted_missing += 1
        elif default_reason == 'invalid':
            defaulted_invalid += 1

        current_tag = full_entity.security_tag
        if current_tag == mapped_tag:
            skipped_already_set += 1
            continue

        if default_reason == 'missing':
            display_access_value = f"{access_value} (defaulted, field missing)"
        elif default_reason == 'invalid':
            display_access_value = f"{access_value} (defaulted, invalid value '{raw_access_value}')"
        else:
            display_access_value = access_value
        planned_changes.append((entity, full_entity, current_tag, mapped_tag, display_access_value))

    print(f"\n{'='*90}")
    print(f"{len(planned_changes)} entities need a security tag update (out of {len(descendants)} scanned)")
    print(f"{'='*90}")
    if planned_changes:
        print(f"{'Reference':<38} {'Title':<30} {'Current':<10} {'New'}")
        print("-" * 90)
        for entity, full_entity, current_tag, mapped_tag, access_value in planned_changes:
            title = (full_entity.title or '')[:28]
            print(f"{entity.reference:<38} {title:<30} {current_tag or '-':<10} {mapped_tag}")
    print(f"\nSkipped (already correct): {skipped_already_set}")
    print(f"Defaulted to '{DEFAULT_TAG_WHEN_MISSING}': {defaulted_missing} missing icaew:Access value, "
          f"{defaulted_invalid} unrecognised icaew:Access value")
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
    for i, (entity, full_entity, current_tag, mapped_tag, access_value) in enumerate(planned_changes, 1):
        try:
            client.security_tag_async(full_entity, mapped_tag)
            logger.info(f"[{i}/{len(planned_changes)}] Set security tag '{mapped_tag}' on {entity.reference} "
                        f"(was '{current_tag}', icaew:Access='{access_value}')")
            updated += 1
        except Exception as e:
            logger.error(f"Failed to update security tag for {entity.reference}: {e}")
            failed += 1

    print(f"\n{'='*90}")
    print(f"Security tag updates initiated: {updated} succeeded, {failed} failed")
    print("Note: security_tag_async updates run as background jobs in Preservica; allow time for them to complete.")
    print(f"{'='*90}\n")

    if failed:
        logger.warning(f"{failed} update(s) failed. Check {log_file} for details.")


if __name__ == '__main__':
    main()
