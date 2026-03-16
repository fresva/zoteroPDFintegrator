"""
Phase 1: Build PDF-to-Zotero mapping CSV
=========================================
This script:
1. Scans your specified PDF folders
2. Detects annotated vs original pairs
3. Extracts metadata from PDFs using GROBID (title, authors, DOI, journal,
   volume, issue, pages, year)
4. Fetches all records from your Zotero library
5. Matches PDFs to Zotero records using a tiered strategy:
       Tier 1: DOI exact match (confidence 100)
       Tier 2: Title + Year (confidence ~90-98)
       Tier 3: Author + Year + Title fragment (confidence ~80-90)
       Tier 4: Author + Year only (confidence ~60-75)
       Tier 5: General fuzzy fallback (confidence varies)
6. Deduplicates (keeps annotated version when same paper found twice)
7. Outputs a CSV for your manual review

Before running:
    pip install pyzotero rapidfuzz python-dotenv requests
    Ensure GROBID is running at localhost:8070

Usage:
    Edit the CONFIG section below, then run:
    python phase1_build_csv.py [--check-uploaded]

    --check-uploaded  Check Zotero for existing PDF attachments and mark
                      matched records as ALREADY_UPLOADED (slower, but useful
                      when re-running in batches)
"""

import os
import re
import csv
import sys
import sqlite3
import logging
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path
from datetime import datetime

import requests
from dotenv import load_dotenv
from pyzotero import zotero
from rapidfuzz import fuzz

# =============================================================================
# CONFIG — edit .env for credentials and base path, edit subfolders below
# =============================================================================

load_dotenv()

ZOTERO_LIBRARY_ID = os.environ["ZOTERO_LIBRARY_ID"]
ZOTERO_API_KEY    = os.environ["ZOTERO_API_KEY"]

# Base folder for all PDFs (set in .env)
PDF_BASE_FOLDER = os.environ["PDF_BASE_FOLDER"]

# Subfolders to scan (relative to PDF_BASE_FOLDER)
PDF_SUBFOLDERS = [
    "innovation",
    "biodiversity",
]

# Resolved full paths
PDF_FOLDERS = [str(Path(PDF_BASE_FOLDER) / sub) for sub in PDF_SUBFOLDERS]

# Confidence threshold (0-100). Matches above this are AUTO, below are REVIEW.
CONFIDENCE_THRESHOLD = 85

# Set to a number to limit PDFs processed (useful for testing). None = no limit.
TEST_LIMIT = None

# GROBID server URL
GROBID_URL = "http://localhost:8070/api/processHeaderDocument"

# Local cache for Zotero records (avoids re-fetching every run)
ZOTERO_CACHE_DB = "zotero_cache.db"

# Output CSV filename (saved in the folder where you run the script)
OUTPUT_CSV = f"zotero_mapping_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"

# =============================================================================
# LOGGING
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("phase1_log.txt", encoding="utf-8"),
    ]
)
log = logging.getLogger(__name__)

# TEI XML namespace
TEI_NS = {"tei": "http://www.tei-c.org/ns/1.0"}

# =============================================================================
# STEP 1: Scan PDF folders and detect annotated/original pairs
# =============================================================================

def scan_pdf_folders(folders, limit=None):
    """
    Scans the given folders recursively for PDF files.
    Detects pairs where an '- annotated' version exists.
    """
    all_pdfs = {}
    for folder in folders:
        folder_path = Path(folder)
        if not folder_path.exists():
            log.warning(f"Folder does not exist, skipping: {folder}")
            continue
        for pdf in folder_path.rglob("*.pdf"):
            all_pdfs[str(pdf)] = pdf

    annotated_paths = {
        p for p in all_pdfs
        if re.search(r'\s*-\s*annotated', Path(p).stem, re.IGNORECASE)
    }

    results = []
    processed = set()

    for path_str, pdf_path in all_pdfs.items():
        if path_str in processed:
            continue

        is_annotated = path_str in annotated_paths

        if is_annotated:
            original_stem = re.sub(
                r'\s*-\s*annotated', '', pdf_path.stem, flags=re.IGNORECASE
            ).strip()
            original_path = pdf_path.parent / f"{original_stem}.pdf"

            results.append({
                'upload_path':   str(pdf_path),
                'has_annotated': True,
                'filename':      pdf_path.name,
            })
            processed.add(path_str)
            if str(original_path) in all_pdfs:
                processed.add(str(original_path))
        else:
            annotated_stem = pdf_path.stem + " - annotated"
            annotated_path = pdf_path.parent / f"{annotated_stem}.pdf"

            if str(annotated_path) in all_pdfs:
                processed.add(path_str)
                continue
            else:
                results.append({
                    'upload_path':   str(pdf_path),
                    'has_annotated': False,
                    'filename':      pdf_path.name,
                })
                processed.add(path_str)

    log.info(f"Found {len(results)} PDFs to process "
             f"({sum(1 for r in results if r['has_annotated'])} annotated versions)")

    if limit:
        log.info(f"TEST MODE: limiting to first {limit} PDFs")
        results = results[:limit]

    return results

# =============================================================================
# STEP 2: Extract metadata from PDFs using GROBID
# =============================================================================

def parse_grobid_tei(tei_xml):
    """Parses GROBID's TEI XML response into a flat dict of metadata fields."""
    root = ET.fromstring(tei_xml)

    # Title
    title_el = root.find(".//tei:titleStmt/tei:title", TEI_NS)
    title = title_el.text.strip() if title_el is not None and title_el.text else ""

    # Authors
    authors = []
    for author in root.findall(".//tei:sourceDesc//tei:author", TEI_NS):
        persname = author.find("tei:persName", TEI_NS)
        if persname is not None:
            forename = persname.find("tei:forename", TEI_NS)
            surname = persname.find("tei:surname", TEI_NS)
            parts = []
            if forename is not None and forename.text:
                parts.append(forename.text.strip())
            if surname is not None and surname.text:
                parts.append(surname.text.strip())
            if parts:
                authors.append(" ".join(parts))

    # DOI
    doi_el = root.find(".//tei:idno[@type='DOI']", TEI_NS)
    doi = doi_el.text.strip() if doi_el is not None and doi_el.text else ""

    # Journal
    journal_el = root.find(".//tei:monogr/tei:title", TEI_NS)
    journal = journal_el.text.strip() if journal_el is not None and journal_el.text else ""

    # Volume
    vol_el = root.find(".//tei:biblScope[@unit='volume']", TEI_NS)
    volume = vol_el.text.strip() if vol_el is not None and vol_el.text else ""

    # Issue
    issue_el = root.find(".//tei:biblScope[@unit='issue']", TEI_NS)
    issue = issue_el.text.strip() if issue_el is not None and issue_el.text else ""

    # Pages
    page_el = root.find(".//tei:biblScope[@unit='page']", TEI_NS)
    if page_el is not None:
        pages = f"{page_el.get('from', '')}-{page_el.get('to', '')}".strip("-")
    else:
        pages = ""

    # Year
    date_el = root.find(".//tei:publicationStmt/tei:date", TEI_NS)
    if date_el is None:
        date_el = root.find(".//tei:date[@type='published']", TEI_NS)
    year = ""
    if date_el is not None:
        when = date_el.get("when", "")
        year_match = re.search(r'(19|20)\d{2}', when)
        year = year_match.group(0) if year_match else ""

    # Abstract
    abstract_el = root.find(".//tei:profileDesc/tei:abstract", TEI_NS)
    abstract = " ".join(abstract_el.itertext()).strip() if abstract_el is not None else ""

    return {
        'extracted_title':   title,
        'extracted_authors': "; ".join(authors),
        'extracted_year':    year,
        'extracted_doi':     doi,
        'extracted_journal': journal,
        'extracted_volume':  volume,
        'extracted_issue':   issue,
        'extracted_pages':   pages,
        'extracted_abstract': abstract[:200],
    }


def extract_pdf_metadata(pdf_records):
    """
    Sends each PDF to GROBID for metadata extraction.
    Falls back to filename parsing if GROBID fails.
    """
    for i, record in enumerate(pdf_records):
        path = record['upload_path']
        log.info(f"[{i+1}/{len(pdf_records)}] Extracting metadata: {record['filename']}")

        metadata = {
            'extracted_title': '', 'extracted_authors': '', 'extracted_year': '',
            'extracted_doi': '', 'extracted_journal': '', 'extracted_volume': '',
            'extracted_issue': '', 'extracted_pages': '', 'extracted_abstract': '',
        }

        try:
            with open(path, "rb") as f:
                response = requests.post(
                    GROBID_URL,
                    files={"input": (Path(path).name, f, "application/pdf")},
                    data={"consolidateHeader": "1"},
                    headers={"Accept": "application/xml"},
                    timeout=60,
                )

            if response.status_code == 200:
                metadata = parse_grobid_tei(response.text)
            else:
                log.warning(f"  GROBID returned status {response.status_code}")

        except requests.ConnectionError:
            log.error("  GROBID not reachable at localhost:8070. Is it running?")
        except Exception as e:
            log.warning(f"  GROBID failed for {record['filename']}: {e}")

        # Fallback: parse the filename for title and year if GROBID didn't get them
        if not metadata['extracted_title']:
            metadata['extracted_title'] = parse_title_from_filename(record['filename'])
            log.info(f"  Using filename fallback: {metadata['extracted_title']}")

        if not metadata['extracted_year']:
            metadata['extracted_year'] = extract_year_from_string(record['filename'])

        record.update(metadata)

        log.info(f"  Title:   {metadata['extracted_title'][:80]}")
        if metadata['extracted_authors']:
            log.info(f"  Authors: {metadata['extracted_authors'][:80]}")
        if metadata['extracted_doi']:
            log.info(f"  DOI:     {metadata['extracted_doi']}")
        if metadata['extracted_journal']:
            log.info(f"  Journal: {metadata['extracted_journal']}")
        if metadata['extracted_year']:
            log.info(f"  Year:    {metadata['extracted_year']}")

    return pdf_records


def parse_title_from_filename(filename):
    """
    Extracts a rough title from a filename like:
        'Anderson 2017.pdf' or 'Carlson et al 2020.pdf'
    """
    stem = Path(filename).stem
    stem = re.sub(r'\s*-\s*annotated', '', stem, flags=re.IGNORECASE).strip()
    stem = stem.replace('_', ' ')
    return stem.strip()


def extract_year_from_string(text):
    """Extracts a 4-digit year (19xx or 20xx) from a string."""
    match = re.search(r'\b(19|20)\d{2}\b', text)
    return match.group(0) if match else ''

# =============================================================================
# STEP 3: Fetch all Zotero records
# =============================================================================

def _init_cache_db(db_path):
    """Creates the cache DB and tables if they don't exist."""
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS zotero_records (
            zotero_key    TEXT PRIMARY KEY,
            title         TEXT,
            first_author  TEXT,
            year          TEXT,
            doi           TEXT,
            item_type     TEXT
        )
    """)
    conn.commit()
    return conn


def _get_remote_item_count(library_id, api_key):
    """Asks the Zotero API for the total number of top-level items."""
    zot = zotero.Zotero(library_id, 'user', api_key)
    zot.top(limit=1)
    return int(zot.request.headers.get('Total-Results', 0))


def fetch_zotero_records(library_id, api_key):
    """
    Fetches all top-level items from the Zotero library.
    Uses a local SQLite cache — only re-fetches when the remote
    item count has changed.
    """
    conn = _init_cache_db(ZOTERO_CACHE_DB)

    # Check remote item count
    log.info("Checking Zotero library for changes...")
    remote_count = _get_remote_item_count(library_id, api_key)

    # Check cached count
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'item_count'"
    ).fetchone()
    cached_count = int(row[0]) if row else -1

    if cached_count == remote_count:
        # Load from cache
        log.info(f"Zotero cache is current ({remote_count} items). Loading from {ZOTERO_CACHE_DB}")
        rows = conn.execute("SELECT * FROM zotero_records").fetchall()
        records = [
            {
                'zotero_key':          r[0],
                'zotero_title':        r[1],
                'zotero_first_author': r[2],
                'zotero_year':         r[3],
                'zotero_doi':          r[4],
                'zotero_item_type':    r[5],
            }
            for r in rows
        ]
        log.info(f"Loaded {len(records)} records from cache "
                 f"({sum(1 for r in records if r['zotero_doi'])} with DOI)")
        conn.close()
        return records

    # Cache miss — fetch everything from API
    log.info(f"Cache outdated (cached={cached_count}, remote={remote_count}). "
             f"Fetching all records from Zotero API...")
    zot = zotero.Zotero(library_id, 'user', api_key)
    items = zot.everything(zot.top())

    records = []
    for item in items:
        data      = item.get('data', {})
        item_type = data.get('itemType', '')

        if item_type in ('attachment', 'note', 'annotation'):
            continue

        title = data.get('title', '').strip()
        if not title:
            continue

        creators     = data.get('creators', [])
        first_author = ''
        if creators:
            first_author = creators[0].get('lastName', '') or \
                           creators[0].get('name', '')

        date = data.get('date', '')
        year_match = re.search(r'\b(19|20)\d{2}\b', date)
        year = year_match.group(0) if year_match else ''

        doi = data.get('DOI', '').strip()

        records.append({
            'zotero_key':          item['key'],
            'zotero_title':        title,
            'zotero_first_author': first_author,
            'zotero_year':         year,
            'zotero_doi':          doi,
            'zotero_item_type':    item_type,
        })

    # Update cache
    conn.execute("DELETE FROM zotero_records")
    conn.executemany(
        "INSERT INTO zotero_records VALUES (?, ?, ?, ?, ?, ?)",
        [(r['zotero_key'], r['zotero_title'], r['zotero_first_author'],
          r['zotero_year'], r['zotero_doi'], r['zotero_item_type'])
         for r in records]
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('item_count', ?)",
        (str(remote_count),)
    )
    conn.commit()
    conn.close()

    log.info(f"Fetched and cached {len(records)} Zotero records "
             f"({sum(1 for r in records if r['zotero_doi'])} with DOI)")
    return records

# =============================================================================
# STEP 4: Tiered matching
# =============================================================================

def match_pdfs_to_zotero(pdf_records, zotero_records, threshold):
    """
    Matches each PDF to a Zotero record using a tiered strategy:
        Tier 1: DOI exact match                    → confidence 100
        Tier 2: Title + Year (high fuzzy)          → confidence ~90-98
        Tier 3: Author + Year + Title fragment     → confidence ~80-90
        Tier 4: Author + Year only                 → confidence ~60-75
        Tier 5: General fuzzy fallback             → confidence varies
    """
    log.info("Matching PDFs to Zotero records (tiered strategy)...")

    # Build lookup indexes for faster matching
    doi_index = {}
    for i, r in enumerate(zotero_records):
        if r['zotero_doi']:
            doi_index[r['zotero_doi'].lower()] = i

    for pdf_record in pdf_records:
        match = _try_all_tiers(pdf_record, zotero_records, doi_index, threshold)
        pdf_record.update(match)

        action = match['action']
        if action in ('REVIEW_AMBIGUOUS', 'REVIEW_LOW_CONFIDENCE'):
            log.warning(f"  {action}: {pdf_record['filename']} "
                        f"(score={match['match_confidence']}, "
                        f"method={match['match_method']})")
        elif action == 'NO_MATCH':
            log.warning(f"  NO MATCH: {pdf_record['filename']}")
        else:
            log.info(f"  MATCHED: {pdf_record['filename']} → "
                     f"{match['zotero_title'][:50]}... "
                     f"(score={match['match_confidence']}, "
                     f"method={match['match_method']})")

    return pdf_records


def _try_all_tiers(pdf_record, zotero_records, doi_index, threshold):
    """Runs through matching tiers in order, returns first successful match."""

    # --- Tier 1: DOI exact match ---
    pdf_doi = pdf_record.get('extracted_doi', '').lower()
    if pdf_doi and pdf_doi in doi_index:
        idx = doi_index[pdf_doi]
        matched = zotero_records[idx]
        return _build_match_result(matched, confidence=100,
                                   method="DOI", action="UPLOAD")

    # --- Tier 2: Title + Year ---
    pdf_title = pdf_record.get('extracted_title', '').lower()
    pdf_year  = pdf_record.get('extracted_year', '')
    if not pdf_year:
        pdf_year = extract_year_from_string(pdf_record.get('filename', ''))

    best = _fuzzy_search_title_year(pdf_title, pdf_year, zotero_records)
    if best and best['score'] >= 90:
        return _build_match_result(
            best['record'], confidence=best['score'],
            second_best=best['second_best'],
            method="TITLE_YEAR",
            action=_decide_action(best['score'], best['second_best'], threshold)
        )

    # --- Tier 3: Author + Year + Title fragment ---
    pdf_authors = pdf_record.get('extracted_authors', '').lower()
    filename_parsed = parse_title_from_filename(pdf_record['filename']).lower()

    best = _fuzzy_search_author_year_title(
        pdf_authors, pdf_year, pdf_title, filename_parsed, zotero_records
    )
    if best and best['score'] >= 80:
        return _build_match_result(
            best['record'], confidence=best['score'],
            second_best=best['second_best'],
            method="AUTHOR_YEAR_TITLE",
            action=_decide_action(best['score'], best['second_best'], threshold)
        )

    # --- Tier 4: Author + Year only (from filename) ---
    best = _fuzzy_search_author_year(filename_parsed, zotero_records)
    if best and best['score'] >= 60:
        # Author+year is weak — always flag for review unless very strong
        action = _decide_action(best['score'], best['second_best'], threshold)
        if action == "UPLOAD" and best['score'] < 90:
            action = "REVIEW_LOW_CONFIDENCE"
        return _build_match_result(
            best['record'], confidence=best['score'],
            second_best=best['second_best'],
            method="AUTHOR_YEAR",
            action=action
        )

    # --- Tier 5: General fuzzy fallback ---
    pdf_string = " ".join(filter(None, [
        pdf_authors, pdf_title, filename_parsed
    ]))
    best = _fuzzy_search_general(pdf_string, zotero_records)
    if best and best['score'] >= 50:
        action = _decide_action(best['score'], best['second_best'], threshold)
        return _build_match_result(
            best['record'], confidence=best['score'],
            second_best=best['second_best'],
            method="FUZZY_GENERAL",
            action=action
        )

    # --- No match found ---
    return _build_match_result(None, confidence=0, method="NONE", action="NO_MATCH")


def _fuzzy_search_title_year(pdf_title, pdf_year, zotero_records):
    """Tier 2: Match on title similarity, boosted by year agreement."""
    if not pdf_title:
        return None

    best_score = 0
    best_idx   = -1
    second_best = 0

    for i, zr in enumerate(zotero_records):
        zt = zr['zotero_title'].lower()
        score = fuzz.token_set_ratio(pdf_title, zt)

        # Bonus if years match; penalty if they disagree
        if pdf_year and zr['zotero_year']:
            if pdf_year == zr['zotero_year']:
                score = min(100, score + 5)
            else:
                score = max(0, score - 15)

        if score > best_score:
            second_best = best_score
            best_score  = score
            best_idx    = i
        elif score > second_best:
            second_best = score

    if best_idx >= 0:
        return {'record': zotero_records[best_idx],
                'score': best_score, 'second_best': second_best}
    return None


def _fuzzy_search_author_year_title(pdf_authors, pdf_year, pdf_title,
                                     filename_parsed, zotero_records):
    """Tier 3: Combined author + year + title fragment matching."""
    pdf_string = " ".join(filter(None, [pdf_authors, pdf_year, pdf_title]))
    if not pdf_string.strip():
        pdf_string = filename_parsed

    best_score = 0
    best_idx   = -1
    second_best = 0

    for i, zr in enumerate(zotero_records):
        z_string = " ".join(filter(None, [
            zr['zotero_first_author'].lower(),
            zr['zotero_year'],
            zr['zotero_title'].lower()
        ]))
        score = fuzz.token_set_ratio(pdf_string, z_string)

        if score > best_score:
            second_best = best_score
            best_score  = score
            best_idx    = i
        elif score > second_best:
            second_best = score

    if best_idx >= 0:
        return {'record': zotero_records[best_idx],
                'score': best_score, 'second_best': second_best}
    return None


def _fuzzy_search_author_year(filename_parsed, zotero_records):
    """Tier 4: Match just author + year from filename."""
    if not filename_parsed:
        return None

    best_score = 0
    best_idx   = -1
    second_best = 0

    for i, zr in enumerate(zotero_records):
        z_string = " ".join(filter(None, [
            zr['zotero_first_author'].lower(),
            zr['zotero_year'],
        ]))
        score = fuzz.token_set_ratio(filename_parsed, z_string)

        if score > best_score:
            second_best = best_score
            best_score  = score
            best_idx    = i
        elif score > second_best:
            second_best = score

    if best_idx >= 0:
        return {'record': zotero_records[best_idx],
                'score': best_score, 'second_best': second_best}
    return None


def _fuzzy_search_general(pdf_string, zotero_records):
    """Tier 5: Last-resort general fuzzy match."""
    if not pdf_string.strip():
        return None

    best_score = 0
    best_idx   = -1
    second_best = 0

    for i, zr in enumerate(zotero_records):
        z_string = " ".join(filter(None, [
            zr['zotero_first_author'].lower(),
            zr['zotero_year'],
            zr['zotero_title'].lower()
        ]))
        score = fuzz.token_set_ratio(pdf_string, z_string)

        if score > best_score:
            second_best = best_score
            best_score  = score
            best_idx    = i
        elif score > second_best:
            second_best = score

    if best_idx >= 0:
        return {'record': zotero_records[best_idx],
                'score': best_score, 'second_best': second_best}
    return None


def _decide_action(score, second_best, threshold):
    """Determines action based on score, gap to second best, and threshold."""
    ambiguous = (score - second_best) < 10
    if score >= threshold and not ambiguous:
        return "UPLOAD"
    elif score >= threshold and ambiguous:
        return "REVIEW_AMBIGUOUS"
    else:
        return "REVIEW_LOW_CONFIDENCE"


def _build_match_result(record, confidence, method, action,
                        second_best=0):
    """Builds the dict that gets merged into the PDF record."""
    if record:
        return {
            'zotero_key':          record['zotero_key'],
            'zotero_title':        record['zotero_title'],
            'zotero_first_author': record['zotero_first_author'],
            'zotero_year':         record['zotero_year'],
            'zotero_doi':          record.get('zotero_doi', ''),
            'match_confidence':    confidence,
            'second_best_score':   second_best,
            'match_method':        method,
            'action':              action,
        }
    else:
        return {
            'zotero_key':          '',
            'zotero_title':        '',
            'zotero_first_author': '',
            'zotero_year':         '',
            'zotero_doi':          '',
            'match_confidence':    0,
            'second_best_score':   0,
            'match_method':        method,
            'action':              action,
        }

# =============================================================================
# STEP 4b: Deduplicate — keep best PDF per Zotero record
# =============================================================================

def deduplicate_by_zotero_key(pdf_records):
    """
    When multiple PDFs match the same Zotero record, keep only the best.
    Priority: annotated > non-annotated, then higher confidence.
    """
    groups = defaultdict(list)
    no_match = []
    for r in pdf_records:
        key = r.get('zotero_key', '')
        if not key:
            no_match.append(r)
        else:
            groups[key].append(r)

    kept = []
    for key, candidates in groups.items():
        if len(candidates) == 1:
            kept.append(candidates[0])
            continue

        candidates.sort(key=lambda r: (
            -int(r.get('has_annotated', False)),
            -r.get('match_confidence', 0),
        ))

        winner = candidates[0]
        kept.append(winner)

        for loser in candidates[1:]:
            loser['action'] = 'DUPLICATE_SKIPPED'
            loser['duplicate_of'] = winner['filename']
            kept.append(loser)
            log.info(f"  DUPLICATE: {loser['filename']} → keeping {winner['filename']}")

    duplicates_found = sum(1 for r in kept if r.get('action') == 'DUPLICATE_SKIPPED')
    if duplicates_found:
        log.info(f"Deduplication: {duplicates_found} duplicate(s) found and marked")

    return kept + no_match

# =============================================================================
# STEP 4c: Mark records that already have PDFs in Zotero
# =============================================================================

def mark_already_uploaded(pdf_records, library_id, api_key):
    """
    Checks Zotero for existing PDF attachments on matched records.
    Overrides action to ALREADY_UPLOADED for those that already have a PDF.
    """
    zot = zotero.Zotero(library_id, 'user', api_key)

    # Collect unique zotero_keys that have a match
    keys_to_check = list({
        r['zotero_key'] for r in pdf_records
        if r.get('zotero_key') and r.get('action') not in ('NO_MATCH', 'DUPLICATE_SKIPPED')
    })

    if not keys_to_check:
        return pdf_records

    log.info(f"Checking {len(keys_to_check)} Zotero records for existing PDFs...")
    already_has_pdf = set()

    for i, key in enumerate(keys_to_check):
        if (i + 1) % 20 == 0:
            log.info(f"  Checked {i+1}/{len(keys_to_check)} records...")
        try:
            children = zot.children(key)
            for child in children:
                content_type = child.get('data', {}).get('contentType', '')
                if content_type == 'application/pdf':
                    already_has_pdf.add(key)
                    break
        except Exception as e:
            log.warning(f"  Could not check attachments for {key}: {e}")

    # Mark matching records
    marked = 0
    for r in pdf_records:
        if r.get('zotero_key') in already_has_pdf:
            r['action'] = 'ALREADY_UPLOADED'
            marked += 1

    log.info(f"Marked {marked} record(s) as ALREADY_UPLOADED")
    return pdf_records

# =============================================================================
# STEP 5: Write CSV
# =============================================================================

def write_csv(pdf_records, output_path):
    """
    Writes the mapping CSV.

    Columns you may edit in the CSV:
        action     — change to UPLOAD, SKIP, or leave as REVIEW_*
        zotero_key — correct the Zotero key if the match is wrong
    """
    fieldnames = [
        'action',
        'match_confidence',
        'match_method',
        'second_best_score',
        'filename',
        'has_annotated',
        'upload_path',
        'extracted_title',
        'extracted_authors',
        'extracted_year',
        'extracted_doi',
        'extracted_journal',
        'extracted_volume',
        'extracted_issue',
        'extracted_pages',
        'zotero_key',
        'zotero_title',
        'zotero_first_author',
        'zotero_year',
        'zotero_doi',
        'duplicate_of',
    ]

    with open(output_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()

        sorted_records = sorted(
            pdf_records,
            key=lambda r: (
                0 if r.get('action') == 'NO_MATCH'
                else 0.5 if 'REVIEW' in r.get('action', '')
                else 1 if r.get('action') == 'UPLOAD'
                else 2 if r.get('action') == 'DUPLICATE_SKIPPED'
                else 3 if r.get('action') == 'ALREADY_UPLOADED'
                else 1.5,
                -r.get('match_confidence', 0)
            )
        )
        writer.writerows(sorted_records)

    log.info(f"CSV written to: {output_path}")

    counts = Counter(r.get('action', 'UNKNOWN') for r in pdf_records)
    log.info("--- Summary ---")
    for action, count in sorted(counts.items()):
        log.info(f"  {action}: {count}")

# =============================================================================
# MAIN
# =============================================================================

def main():
    check_uploaded = "--check-uploaded" in sys.argv

    log.info("=== Phase 1: Building Zotero mapping CSV ===")

    # Step 1: Scan folders
    pdf_records = scan_pdf_folders(PDF_FOLDERS, limit=TEST_LIMIT)
    if not pdf_records:
        log.error("No PDFs found. Check your PDF_FOLDERS config.")
        return

    # Step 2: Extract metadata with GROBID
    pdf_records = extract_pdf_metadata(pdf_records)

    # Step 3: Fetch Zotero records
    zotero_records = fetch_zotero_records(ZOTERO_LIBRARY_ID, ZOTERO_API_KEY)
    if not zotero_records:
        log.error("No Zotero records fetched. Check your API credentials.")
        return

    # Step 4: Match (tiered strategy)
    pdf_records = match_pdfs_to_zotero(pdf_records, zotero_records, CONFIDENCE_THRESHOLD)

    # Step 4b: Deduplicate
    pdf_records = deduplicate_by_zotero_key(pdf_records)

    # Step 4c: Check for already-uploaded PDFs (optional, slower)
    if check_uploaded:
        pdf_records = mark_already_uploaded(
            pdf_records, ZOTERO_LIBRARY_ID, ZOTERO_API_KEY
        )

    # Step 5: Write CSV
    write_csv(pdf_records, OUTPUT_CSV)

    log.info("=== Phase 1 complete. Review the CSV, then run phase2_upload.py ===")


if __name__ == "__main__":
    main()
