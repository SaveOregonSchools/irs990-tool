"""Read-only original filing resolution shared by downloads and name verification."""
import json
import os
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path, PurePosixPath
from typing import Optional

from common import configured_xml_root, connect_ro, request_result


DEFAULT_INVENTORY = Path(
    os.getenv("IRS_XML_INVENTORY_PATH", Path(__file__).resolve().parents[1] / "db" / "irs990_sources.db")
).expanduser().resolve()
SOURCE_INVENTORY_DB_PATH = DEFAULT_INVENTORY


def object_id_from_filing_id(filing_id: str) -> str:
    value = (filing_id or "").strip()
    lower = value.lower()
    for suffix in ("_public", "_private"):
        if lower.endswith(suffix):
            return value[:-len(suffix)]
    return value


def _portable_relative_path(value: object) -> str:
    text = str(value or "").strip().replace("\\", "/")
    pure = PurePosixPath(text)
    if not text or pure.is_absolute() or (pure.parts and pure.parts[0].endswith(":")):
        raise ValueError(f"inventory path must be relative: {value}")
    parts = [part for part in pure.parts if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"invalid inventory relative path: {value}")
    return PurePosixPath(*parts).as_posix()


def _path_key(value: object) -> str:
    return str(value or "").replace("\\", "/").strip("/").casefold()


def _resolved_inventory_source(relative_path: object, legacy_source_file: object) -> Optional[Path]:
    xml_root = request_result(__name__, os.getenv("IRS_XML_ROOT"), configured_xml_root)
    if xml_root:
        try:
            relative = _portable_relative_path(relative_path)
            candidate = xml_root.joinpath(*PurePosixPath(relative).parts).resolve()
            if (candidate == xml_root or xml_root in candidate.parents) and candidate.is_file():
                return candidate
        except ValueError:
            return None
        return None

    # Backward compatibility for Windows sidecars created before IRS_XML_ROOT.
    # Once a root is configured it is authoritative and absolute legacy paths
    # are not allowed to bypass it.
    legacy = Path(str(legacy_source_file or ""))
    return legacy if legacy.is_file() else None


def _acquired_filing_source(filing_id: str, *, main_db=None) -> Optional[Path]:
    """Resolve a new filing only through a completed, hash-verified IRS batch."""
    configured = (os.getenv("IRS_XML_ACQUISITION_ROOT") or "").strip()
    if not configured or not Path(configured).is_absolute():
        return None

    from inspect_irs_filing_batches import BATCH_RE, XML_FILENAME_RE
    from stage_irs_filing_batches import checked_file

    filename = filing_id + ".xml"
    match = XML_FILENAME_RE.fullmatch(filename)
    if not match:
        return None
    try:
        with (nullcontext(main_db) if main_db is not None else closing(connect_ro())) as main:
            filing = main.execute(
                "SELECT source_file, ein, return_type FROM returns WHERE filing_id = ?", (filing_id,)
            ).fetchone()
        if not filing or not filing[0]:
            return None
        # The stored machine-specific path only identifies a batch. Never open it directly.
        source = PurePosixPath(filing[0].replace("\\", "/"))
        batch = source.parent.name
        if source.name != filename or not BATCH_RE.fullmatch(batch):
            return None
        root = Path(configured).resolve(strict=True)
        xml = root / batch / filename
        receipt = root / ".acquisition" / batch / "receipt.sqlite"
        if xml.resolve(strict=True) != xml or receipt.resolve(strict=True) != receipt:
            return None
        with closing(sqlite3.connect(receipt.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("PRAGMA trusted_schema = OFF")
            meta = dict(conn.execute(
                "SELECT name, value FROM metadata WHERE name IN ('batch', 'completed_at', 'preflight_verified_at')"
            ))
            if (json.loads(meta["batch"]) != batch or not json.loads(meta["completed_at"])
                    or not json.loads(meta["preflight_verified_at"])):
                return None
            row = conn.execute(
                """SELECT archive_member, xml_bytes, xml_sha256, preflight_json FROM files
                   WHERE object_id = ? AND disposition IN ('preflight_ok', 'preflight_with_caveats')""",
                (match["object_id"],),
            ).fetchone()
        if not row or PurePosixPath(row[0]).name != filename:
            return None
        audit = json.loads(row[3])
        if (audit["status"], audit["filing_id"], audit["ein"], audit["return_type"]) != (
            "ok", filing_id, filing[1], filing[2]
        ):
            return None
        checked_file(xml, row[1], row[2])
        return xml
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        return None


def preferred_inventory_source(rows, filing_id: str, *, main_db=None) -> Optional[Path]:
    # Existing quarantine and duplicate decisions take precedence over later acquisitions.
    if not rows:
        return _acquired_filing_source(filing_id, main_db=main_db)
    candidates = []
    for row in rows:
        relative_path = row[2]
        source_path = _resolved_inventory_source(relative_path, row[3])
        quarantine_status = row[6]
        if quarantine_status or source_path is None:
            continue
        source_key = _path_key(relative_path)
        keep_key = _path_key(row[5])
        is_kept_source = bool(keep_key) and (
            source_key == keep_key or keep_key.endswith(f"/{source_key}")
        )
        status_rank = {
            "unique": 0,
            "primary_duplicate_group": 0,
            "exact_duplicate": 1,
            "object_id_conflict": 2,
        }.get(row[4], 3)
        candidates.append((
            0 if row[0] == filing_id else 1,
            0 if is_kept_source else 1,
            status_rank,
            len(source_path.parts),
            str(source_path).casefold(),
            source_path,
        ))
    return min(candidates)[-1] if candidates else None


def open_inventory():
    return sqlite3.connect(SOURCE_INVENTORY_DB_PATH.as_uri() + "?mode=ro&immutable=1", uri=True)


def inventory_groups(inventory, filing_ids):
    """Retain every duplicate and quarantine record for the requested IDs."""
    keys = {fid: object_id_from_filing_id(fid) for fid in filing_ids}
    by_object = {key: [] for key in keys.values()}
    if by_object:
        placeholders = ",".join("?" for _ in by_object)
        for row in inventory.execute(f"""
            SELECT filing_id, object_id, relative_path, source_file,
                   duplicate_status, keep_source_file, quarantine_status
            FROM source_files
            WHERE object_id IN ({placeholders})
            ORDER BY source_file COLLATE NOCASE
        """, list(by_object)):
            by_object.setdefault(str(row[1]), []).append(row)
    return {fid: by_object[key] for fid, key in keys.items()}


def inventory_rows(inventory, filing_id: str):
    return inventory_groups(inventory, [filing_id])[filing_id]
