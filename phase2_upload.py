"""
Phase 2: Upload PDFs to Zotero
================================
This script:
1. Reads the reviewed CSV from Phase 1
2. Checks which Zotero records already have PDF attachments (skip those)
3. Uploads PDFs marked as UPLOAD as stored copies to their matched Zotero records
4. Creates symlinks for unmapped/skipped PDFs in a review folder
5. Logs every action taken

Before running:
    - Review the Phase 1 CSV:
        * Change action to UPLOAD for rows you approve
        * Change action to SKIP for rows you want to ignore
        * Leave REVIEW_* rows as-is if unsure (they won't be uploaded)
        * Correct zotero_key if a match is wrong
    - Only rows with action=UPLOAD will be processed

Usage:
    python phase2_upload.py <path_to_reviewed_csv>
"""

import os
import sys
import csv
import logging
from pathlib import Path
from datetime import datetime

from dotenv import load_dotenv
from pyzotero import zotero

# =============================================================================
# CONFIG
# =============================================================================

load_dotenv()

ZOTERO_LIBRARY_ID = os.environ["ZOTERO_LIBRARY_ID"]
ZOTERO_API_KEY    = os.environ["ZOTERO_API_KEY"]

# Folder where symlinks to unmapped PDFs will be created
UNMAPPED_FOLDER = "unmapped_pdfs"

# =============================================================================
# LOGGING
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("phase2_log.txt", encoding="utf-8"),
    ]
)
log = logging.getLogger(__name__)

# =============================================================================
# HELPERS
# =============================================================================

def get_items_with_attachments(zot, zotero_keys):
    """
    Checks which Zotero records already have PDF attachments.
    Returns a set of zotero_keys that already have at least one PDF.
    """
    log.info("Checking for existing PDF attachments in Zotero...")
    already_attached = set()

    for i, key in enumerate(zotero_keys):
        if (i + 1) % 20 == 0:
            log.info(f"  Checked {i+1}/{len(zotero_keys)} records...")
        try:
            children = zot.children(key)
            for child in children:
                content_type = child.get('data', {}).get('contentType', '')
                if content_type == 'application/pdf':
                    already_attached.add(key)
                    break
        except Exception as e:
            log.warning(f"  Could not check attachments for {key}: {e}")

    log.info(f"  {len(already_attached)} record(s) already have PDF attachments")
    return already_attached


def create_unmapped_symlinks(rows, unmapped_folder):
    """
    Creates symlinks in a dedicated folder for PDFs that were not uploaded,
    so the user can review and manually attach them.
    """
    unmapped = [r for r in rows
                if r.get('action', '').strip() not in ('UPLOAD', 'DUPLICATE_SKIPPED')]

    if not unmapped:
        log.info("No unmapped PDFs to symlink.")
        return

    folder = Path(unmapped_folder)
    folder.mkdir(exist_ok=True)

    created = 0
    for row in unmapped:
        src = Path(row['upload_path'])
        if not src.exists():
            continue

        link_name = folder / src.name
        # Avoid collisions by appending parent folder name
        if link_name.exists() or link_name.is_symlink():
            parent_name = src.parent.name
            link_name = folder / f"{parent_name} - {src.name}"

        if not link_name.exists():
            link_name.symlink_to(src.resolve())
            created += 1

    log.info(f"Created {created} symlinks in '{unmapped_folder}/' "
             f"({len(unmapped)} unmapped PDFs)")

# =============================================================================
# MAIN
# =============================================================================

def main():
    if len(sys.argv) < 2:
        print("Usage: python phase2_upload.py <path_to_reviewed_csv>")
        sys.exit(1)

    csv_path = sys.argv[1]
    if not Path(csv_path).exists():
        log.error(f"CSV not found: {csv_path}")
        sys.exit(1)

    # Read the reviewed CSV
    with open(csv_path, 'r', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    upload_rows = [r for r in rows if r.get('action', '').strip() == 'UPLOAD']
    log.info(f"CSV has {len(rows)} rows, {len(upload_rows)} marked for UPLOAD")

    if not upload_rows:
        log.info("Nothing to upload. Mark rows as UPLOAD in the CSV first.")
        # Still create symlinks for unmapped
        create_unmapped_symlinks(rows, UNMAPPED_FOLDER)
        return

    # Connect to Zotero
    zot = zotero.Zotero(ZOTERO_LIBRARY_ID, 'user', ZOTERO_API_KEY)

    # Check which records already have PDFs attached
    upload_keys = list({r['zotero_key'] for r in upload_rows if r.get('zotero_key')})
    already_attached = get_items_with_attachments(zot, upload_keys)

    # Filter out rows where PDF is already attached
    to_upload = []
    skipped_existing = 0
    for row in upload_rows:
        if row.get('zotero_key') in already_attached:
            row['upload_status'] = 'SKIPPED_ALREADY_HAS_PDF'
            skipped_existing += 1
            log.info(f"  Skipping {row['filename']} — Zotero record already has a PDF")
        else:
            to_upload.append(row)

    if skipped_existing:
        log.info(f"Skipped {skipped_existing} record(s) that already have PDFs")

    # Confirm before proceeding
    if to_upload:
        print(f"\nAbout to upload {len(to_upload)} PDF(s) to Zotero.")
        print("Each PDF will be stored as a copy on the matched Zotero record.\n")

        for i, row in enumerate(to_upload[:5]):
            print(f"  {i+1}. {row['filename']} → {row['zotero_title'][:60]}...")
        if len(to_upload) > 5:
            print(f"  ... and {len(to_upload) - 5} more")

        confirm = input("\nProceed? (yes/no): ").strip().lower()
        if confirm != 'yes':
            log.info("Aborted by user.")
            return
    else:
        log.info("All UPLOAD rows already have PDFs attached. Nothing to do.")

    # Upload each PDF
    success_count = 0
    fail_count    = 0
    results       = []

    for i, row in enumerate(to_upload):
        filename    = row['filename']
        upload_path = row['upload_path']
        zotero_key  = row['zotero_key']

        log.info(f"[{i+1}/{len(to_upload)}] Uploading: {filename}")

        if not Path(upload_path).exists():
            log.error(f"  File not found: {upload_path}")
            results.append({**row, 'upload_status': 'FILE_NOT_FOUND'})
            fail_count += 1
            continue

        if not zotero_key:
            log.error(f"  No Zotero key for: {filename}")
            results.append({**row, 'upload_status': 'NO_KEY'})
            fail_count += 1
            continue

        try:
            zot.attachment_simple([upload_path], zotero_key)
            log.info(f"  OK: attached to {zotero_key}")
            results.append({**row, 'upload_status': 'OK'})
            success_count += 1
        except Exception as e:
            log.error(f"  FAILED: {e}")
            results.append({**row, 'upload_status': f'ERROR: {e}'})
            fail_count += 1

    # Write results log
    results_csv = f"phase2_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    all_results = results + [r for r in upload_rows if 'upload_status' in r and r not in results]
    if all_results:
        fieldnames = list(all_results[0].keys())
        with open(results_csv, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(all_results)

    # Create symlinks for unmapped PDFs
    create_unmapped_symlinks(rows, UNMAPPED_FOLDER)

    log.info("--- Summary ---")
    log.info(f"  Uploaded:         {success_count}")
    log.info(f"  Failed:           {fail_count}")
    log.info(f"  Skipped (exists): {skipped_existing}")
    log.info(f"  Results CSV:      {results_csv}")
    log.info(f"  Unmapped folder:  {UNMAPPED_FOLDER}/")
    log.info("=== Phase 2 complete ===")


if __name__ == "__main__":
    main()
