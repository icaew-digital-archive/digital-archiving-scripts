# pypreservica scripts

Scripts for interacting with the Preservica API — exporting metadata, updating records, downloading assets, and more.

---

## Setup

Create a `.env` file in the directory you run the scripts from:

```
USERNAME=""
PASSWORD=""
TENANT=""
SERVER="eu.preservica.com"
```

---

## Workflow order

The `a–d` scripts reflect a typical metadata update workflow:

```
a_get_metadata.py           → export current metadata to CSV
b_delete_metadata.py        → clear existing metadata
c_add_metadata_from_csv.py  → write new metadata from CSV
d_update_xip_from_csv.py    → update titles / descriptions / security tags
```

`e_replace_metadata_from_csv.py` does the job of `b` + `c` in one pass, asset by asset, without clearing everything first.

---

## `a_get_metadata.py`

Export metadata, checksums, and file format information from Preservica to a CSV file.

```bash
python a_get_metadata.py \
    (--preservica-folder-ref <ID> | --references-file <file.txt>) \
    --metadata-csv output.csv \
    [--quick] [options]
```

| Argument | Description |
|---|---|
| `--preservica-folder-ref` | Preservica folder reference ID |
| `--references-file` | Text file of folder/asset reference IDs (one per line) |
| `--metadata-csv` | Output CSV filename (required) |
| `--algorithm` | Checksum algorithm: `MD5`, `SHA1`, `SHA256`, or `ALL` (default: `ALL`) |
| `--new-template` | Use extended Dublin Core elements |
| `--exclude-folders` | Folder references to exclude |
| `--entity-type` | Filter by `assets`, `folders`, or `both` (default: `both`) |
| `--all-generations` | Include all asset generations (default: first generation only) |
| `--quick` | Metadata only, from Preservica's search index: minutes instead of hours (see below) |

### Quick mode (`--quick`)

Reads Preservica's search index, 1,000 entities per request, instead of reading each entity: the 1,696-asset StreamAMG admin folder takes about 12 seconds instead of about 40 minutes. The CSV has one row per entity: `assetId`, `entity.entity_type`, `asset.security_tag`, `entity.title`, `entity.description`, `preservica_path`, then the `dc:` and `icaew:` fields found.

Use it for checks and reports (e.g. counting QA sign-offs), **not** for editing and re-importing with `e_replace_metadata_from_csv.py`, because the index:

- has no checksums or file details (filename, size, extension, generations)
- has no `dc:rights` (not in the tenant's Dublin Core index definition)
- stores `dc:date` as a date, so a year-only date such as `2024` comes back as `2024-01-01`
- merges duplicate DC fragments, so they can't be spotted
- can lag a few minutes behind recent edits

`--references-file` isn't supported in quick mode; `--exclude-folders` and `--entity-type` are.

```bash
python a_get_metadata.py --preservica-folder-ref root --exclude-folders 871eb1fb-e562-4c68-95fa-a04228ba74d0 --metadata-csv quick.csv --quick
```

---

## `b_delete_metadata.py`

Delete ICAEW and OAI_DC metadata from Preservica assets or folders.

```bash
python b_delete_metadata.py \
    (--csv-file <file.csv> | --preservica_folder_ref <ID>)
```

| Argument | Description |
|---|---|
| `--csv-file` | CSV with an `assetId` column listing items to process |
| `--preservica_folder_ref` | Folder ID — processes all descendants |

---

## `c_add_metadata_from_csv.py`

Add metadata to Preservica assets or folders from a CSV. Column names prefixed `dc:` are written as Dublin Core; columns prefixed `icaew:` are written to the ICAEW namespace. Requires an `assetId` column.

```bash
python c_add_metadata_from_csv.py --csv-file <file.csv>
```

---

## `d_update_xip_from_csv.py`

Update Preservica XIP fields (title, description, security tag) from a CSV.

Required columns: `assetId`, `entity.title`, `entity.description`, `asset.security_tag`, `entity.entity_type`.

```bash
python d_update_xip_from_csv.py --csv-file <file.csv>
```

---

## `e_replace_metadata_from_csv.py`

Replace Dublin Core and ICAEW metadata from a CSV, one asset at a time: a gentler alternative to running `b_delete_metadata.py` over everything and then `c_add_metadata_from_csv.py`. Same CSV format as `c_add_metadata_from_csv.py`; an `entity.entity_type` column is used if present.

For each asset and each schema:

| Preservica has | What happens |
|---|---|
| no fragment | added |
| one fragment with the same values | left alone (nothing written) |
| one fragment with different values | updated in place |
| two or more fragments | extra copies removed, the one left updated |
| an unreadable fragment | deleted and added again, for that asset only |

Safety rules: a schema is only touched if the CSV has columns for it (`dc:` or `icaew:`); a row with no values for a schema leaves it alone; only the first row for each `assetId` is used.

```bash
python e_replace_metadata_from_csv.py --csv-file <file.csv> --dry-run   # report only
python e_replace_metadata_from_csv.py --csv-file <file.csv>
```

| Argument | Description |
|---|---|
| `--csv-file` | CSV with an `assetId` column and `dc:` / `icaew:` columns |
| `--only` | `dc` or `icaew`: replace just that schema |
| `--dry-run` | Read from Preservica and log what would change, without writing |
| `--start-at` | Row number to resume from after an interruption |
| `--ids-file` | Only process the asset IDs listed in this file, e.g. the `*_failed.txt` a previous run wrote |
| `--log-dir` | Where to write the log (every action is logged) |
| `--yes` | Skip the confirmation prompt |

---

## `set_security_tag_from_access.py`

Set security tags on assets/folders under a folder to match their `icaew:Access` metadata value (e.g. `icaew:Access` = "closed" → security tag `closed`). Only entities whose current tag differs from the mapped value are updated.

Entities whose `icaew:Access` is missing, empty, or doesn't match one of the tenant's security tags (e.g. a typo, or "staff") are **never changed**: they are listed on screen, in the log, and in `security_tag_not_set_<timestamp>.csv`, so the value can be added or corrected. Run with `--dry-run` first to see both lists.

```bash
python set_security_tag_from_access.py \
    --preservica-folder-ref <ID> \
    [--entity-type {assets,folders,both}] [--exclude-folders <ID> ...] [--dry-run] [--yes] [--pause SECONDS] [--full-walk]
```

| Argument | Description |
|---|---|
| `--preservica-folder-ref` | Preservica folder reference. Enter "root" for the root folder (required) |
| `--entity-type` | Type of entities to process (default: `assets`) |
| `--exclude-folders` | Folder references to skip, with everything inside them (never read or changed) |
| `--dry-run` | Report what would change without updating anything |
| `--yes` | Skip the confirmation prompt |
| `--pause` | Seconds to wait after each Preservica request (default: `0.25`) |
| `--full-walk` | Read every entity one by one instead of using the search index (much slower; for when search is unavailable) |

The script finds entities with Preservica's search index, which returns the security tag and `icaew:Access` of 1,000 entities per request: the whole archive (Admin excluded) takes a few minutes and about 20 requests, instead of most of a day and over 100,000 requests. Only entities that seem to need a change, or have a missing or unrecognised value, are then read directly, so changes and reports always use live values. The starting folder itself is included.

To stay gentle on Preservica (whose firewall once blocked our droplet), it waits `--pause` seconds between requests, and stops if 20 requests fail in a row (for example because access is blocked).

### Running it weekly on a droplet

```bash
./deploy_security_tags.sh root@DROPLET_IP                    # Sundays 02:00 UTC, excluding Admin
./deploy_security_tags.sh root@DROPLET_IP "0 2 * * 6"        # or a custom cron schedule
./deploy_security_tags.sh root@DROPLET_IP "0 2 * * 0" "REF1 REF2"   # or different folders to exclude
```

Copies the script and the local `.env` (owner-only permissions) to `~/security-tags/`, installs pyPreservica in a venv, and adds a cron job that runs it across the whole archive (assets and folders) and applies the changes. Safe to re-run after any change; it never duplicates the cron entry or touches other cron jobs.

Before the first scheduled run, do a dry run and read the table:

```bash
ssh root@DROPLET_IP 'cd ~/security-tags && venv/bin/python set_security_tag_from_access.py --preservica-folder-ref root --entity-type both --exclude-folders 871eb1fb-e562-4c68-95fa-a04228ba74d0 --dry-run'
```

On the droplet: `cron.log` (each run's output), `security_tag_update_log.txt` (every change), and `security_tag_not_set_<timestamp>.csv` (items left unchanged because `icaew:Access` is missing or unrecognised).

Cron runs `security_tags_emailer.py`, which runs the script and then emails the list of items with a missing or unrecognised `icaew:Access` (full list attached as CSV), or a short all-clear, or a failure notice. It sends through the Gmail API with the sitemap tools' `gmail_token.json`. Its settings live only on the droplet, in `~/security-tags/email.env`:

```
EMAIL_FROM=<the Gmail account the token was authorised for>
EMAIL_TO=<recipient>
EMAIL_CC=<optional, comma-separated>
GMAIL_TOKEN=/root/sitemap-monitor/gmail_token.json
```

---

## `metadata_quality_report.py`

Emails a metadata quality report with charts and a spreadsheet. It reads every entity from Preservica's search index (about 60 requests for the whole repository, a few minutes; see `a_get_metadata.py --quick`) and runs rule-based checks, with no AI involved.

```bash
python metadata_quality_report.py --exclude-folders 871eb1fb-e562-4c68-95fa-a04228ba74d0
```

| Argument | Description |
|---|---|
| `--exclude-folders` | Folder references to leave out, with everything inside them |
| `--out-dir` | Where to save the spreadsheet, charts and HTML (default: `reports/`) |
| `--no-email` | Save the report without emailing it |
| `--no-history` | Don't record the run, so the next report still compares with the last real one (for test runs) |

**Checks**

| Group | Check |
|---|---|
| Likely errors | Missing `icaew:Access` (assets and folders); more than one `icaew:Access`; Access that isn't a security tag; security tag different from Access; Preservica title and `dc:title` with different words; stray spaces in a title; `dc:type` and `dc:format` that disagree; assets with no Dublin Core |
| Gaps | Assets with Dublin Core but no `dc:title`, `dc:date`, `dc:type`, `dc:description`, `dc:subject` or `dc:creator`; no `icaew:ContentType` (or "No content type") |
| For review | `icaew:QA` is AI with no reviewer initials; no `icaew:QA` |

**The email** has a QA progress bar; a table of every check's count with the change since the last report; charts (likely errors, missing fields by top-level area, content types, assets by decade, security tags, and a trend once there are two reports); and every likely-error item still unfixed, every report (newly flagged ones marked NEW). The attached spreadsheet has a summary tab and one tab per check listing every item.

Each run saves its counts to `report_history.csv` and the flagged items to `report_last.json` next to the script, for the changes and the trend.

Like `security_tags_emailer.py`, it needs `.env` (Preservica) and `email.env` (`EMAIL_FROM`, `EMAIL_TO`, optional `EMAIL_CC` and `GMAIL_TOKEN`) next to the script, and `matplotlib` and `openpyxl` as well as `pyPreservica`, `python-dotenv` and `requests`. On the droplet it lives in `~/metadata-report` with its own venv.

---

## `download_preservica_assets.py`

Download assets from Preservica with fixity verification.

```bash
python download_preservica_assets.py <output_directory> \
    (--folder <ID> | --folders-file <file> | --asset <ID> | --assets-file <file>) \
    [options]
```

| Argument | Description |
|---|---|
| `output_directory` | Directory to save downloads (positional, required) |
| `--folder` | Single folder ID |
| `--folders-file` | Text file of folder IDs |
| `--asset` | Single asset ID |
| `--assets-file` | Text file of asset IDs |
| `--original-only` | Download first generation (Preservation copy) only |
| `--use-asset-ref` | Use asset reference numbers in filenames |
| `--exclude-extensions` | File extensions to skip (repeatable) |

---

## `move_preservica_assets.py`

Move assets or folders to a target Preservica folder.

```bash
python move_preservica_assets.py \
    (--asset <ID> | --assets-file <file> | --folder <ID> | --folders-file <file>) \
    --destination <folder_ID> [--force]
```

| Argument | Description |
|---|---|
| `--asset` / `--assets-file` | Single asset ID or file of IDs |
| `--folder` / `--folders-file` | Single folder ID or file of IDs |
| `--destination` | Target folder reference ID (required) |
| `--force` | Skip confirmation prompt |

---

## `build_preservica_tree.py`

Build a folder-tree text file from a Preservica CSV export.

```bash
python build_preservica_tree.py <export.csv> [options]
```

| Argument | Description |
|---|---|
| `input_csv` | Full Preservica export CSV (positional) |
| `-o` / `--output` | Output file (default: `<input>-folders-tree.txt`) |
| `-d` / `--depth` | Maximum tree depth |
| `--show-ids` | Append asset IDs after folder names |
| `--include-assets` | Include assets in the tree (default: folders only) |

---

## `manage_thumbnails.py`

Add, remove, download, or check thumbnail images for Preservica assets or folders.

```bash
python manage_thumbnails.py add      <REFERENCE> <IMAGE_PATH> [--file <refs.txt>]
python manage_thumbnails.py remove   <REFERENCE>              [--file <refs.txt>]
python manage_thumbnails.py download <REFERENCE> [OUTPUT_PATH] [--size <SIZE>] [--file <refs.txt>]
python manage_thumbnails.py check    <REFERENCE>              [--file <refs.txt>]
```

---

## `pypreservica-video-package-ingest/video_subtitle_package_ingest.py`

Upload video files and matching `.srt` subtitle files to Preservica as paired assets. Expects a 1:1 filename match between video and subtitle files.

```bash
python pypreservica-video-package-ingest/video_subtitle_package_ingest.py \
    --video_folder <dir> \
    --preservica_folder_id <ID>
```

Supported video formats: `mp4`, `mkv`, `avi`, `mov`, `flv`.
