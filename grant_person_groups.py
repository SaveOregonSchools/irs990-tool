"""Local group keys for recipients entered in the filing's person-name field.

A group is a reporting unit, never permission to copy an EIN or send a model
packet. Only the hash and member ID are persisted in the staging workspace.
"""
from functools import lru_cache

from grant_ai_assist_v1 import (
    clean_text, norm_upper, normalize_address, normalize_name, stable_hash,
    usable_reported_ein, zip5,
)

MEMBERS = "grant_person_recipient_member"
SOURCE_COLUMNS = (
    "id", "recipient_person_nm", "business_name_line1_txt", "business_name_line2_txt", "recipient_ein",
    "us_address_line1_txt", "us_address_line2_txt", "us_city_nm", "us_state_abbreviation_cd", "us_zip_cd",
    "foreign_address_line1_txt", "foreign_city_nm", "foreign_province_or_state_nm",
    "foreign_postal_cd", "foreign_country_cd",
)


@lru_cache(maxsize=65536)
def person_signature(person, street, line2, city, state, postal, country, reported_ein=""):
    """Address lines and person are the original filed strings. The result is local only."""
    label = norm_upper(person)
    if not label:
        return None
    country = norm_upper(country)
    address = clean_text(" ".join(filter(None, (street, line2))))
    # Keep literal labels/addresses when the ordinary ASCII normalizer has no usable tokens.
    name = normalize_name(label) if label.isascii() else label
    site = normalize_address(address) if address.isascii() else norm_upper(address)
    post = (zip5(postal) or norm_upper(postal)) if country == "US" else norm_upper(postal)
    return stable_hash(["filed-person-v1", usable_reported_ein(reported_ein), name or label,
                        site or norm_upper(address), norm_upper(city), norm_upper(state),
                        post, country], "SIG_")


def person_signature_from_grant(row):
    """Return None for ordinary business, mixed-field and unnamed recipients."""
    person = clean_text(row["recipient_person_nm"])
    if not person or clean_text(row["business_name_line1_txt"]) or clean_text(row["business_name_line2_txt"]):
        return None
    domestic_state = clean_text(row["us_state_abbreviation_cd"])
    if not domestic_state and any(clean_text(row[c]) for c in SOURCE_COLUMNS[10:]):
        return person_signature(person, row["foreign_address_line1_txt"], None,
                                row["foreign_city_nm"], row["foreign_province_or_state_nm"],
                                row["foreign_postal_cd"], row["foreign_country_cd"], row["recipient_ein"])
    return person_signature(person, row["us_address_line1_txt"], row["us_address_line2_txt"],
                            row["us_city_nm"], domestic_state, row["us_zip_cd"], "US", row["recipient_ein"])


PENDING = "grant_person_recipient_requeue"


def rebuild(conn, schema):
    """Refresh local membership and identify old organizational groups that it splits."""
    import grant_ai_assist_v1 as ai
    import grant_review_evidence as evidence

    if schema not in ("main", "grant_work"):
        raise ValueError("Invalid grant work schema")
    columns = {r[1] for r in conn.execute("PRAGMA main.table_info(grants)")}
    maps = f"{schema}.{ai.SIG_GRANT_BASE}"
    signatures = f"{schema}.{ai.SIG_BASE}"
    candidates = f"{schema}.{ai.CAND_BASE}"
    table = f"{schema}.{MEMBERS}"
    new = f"{schema}.{MEMBERS}_building"
    pending = f"{schema}.{PENDING}"
    if "recipient_person_nm" not in columns and ai.table_exists(conn, table):
        if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError("The current grants schema lost the filed person-name column.")
    with conn:
        # DDL and data change atomically even on an initially idle SQLite connection.
        conn.execute("SAVEPOINT person_members")
        conn.execute(f"DROP TABLE IF EXISTS {new}")
        conn.execute(f"CREATE TABLE {new}(grant_id INTEGER PRIMARY KEY, signature_hash BLOB NOT NULL)")
        if "recipient_person_nm" in columns:
            selects = [c if c in columns else f"NULL AS {c}" for c in SOURCE_COLUMNS]
            exclude = ""
            if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='grant_monthly_fields'").fetchone():
                from grant_field_stage import ORGANIZATION
                exclude = (f"AND NOT EXISTS (SELECT 1 FROM main.grant_monthly_fields f "
                           f"WHERE f.id=g.id AND (f.applied & {ORGANIZATION})<>0) ")
            rows = conn.execute(f"SELECT {','.join(selects)} FROM main.grants g "
                                "WHERE recipient_person_nm IS NOT NULL AND trim(recipient_person_nm)<>'' "
                                + exclude +
                                "ORDER BY id")
            conn.executemany(f"INSERT INTO {new} VALUES(?,?)",
                             ((r["id"], bytes.fromhex(key[4:])) for r in rows
                              if (key := person_signature_from_grant(r)) is not None))
        conn.execute(f"CREATE TABLE IF NOT EXISTS {pending}(grant_id INTEGER PRIMARY KEY)")
        if ai.table_exists(conn, table):
            # A corrected person-only payment can become eligible for the ordinary
            # pipeline even if this call was otherwise restricted to brand-new IDs.
            conn.execute(f"INSERT OR IGNORE INTO {pending} SELECT old.grant_id FROM {table} old "
                         f"LEFT JOIN {new} p USING(grant_id) WHERE p.grant_id IS NULL")
            conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {new} RENAME TO {MEMBERS}")
        conn.execute(f"CREATE INDEX {schema}.idx_person_members_signature ON {MEMBERS}(signature_hash)")
        if ai.table_exists(conn, maps):
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS changed_person_groups(signature_hash TEXT PRIMARY KEY)")
            conn.execute("DELETE FROM temp.changed_person_groups")
            for members in (table, pending):
                conn.execute(f"INSERT OR IGNORE INTO temp.changed_person_groups SELECT m.signature_hash "
                             f"FROM {members} p JOIN {maps} m USING(grant_id)")
            if conn.execute("SELECT 1 FROM temp.changed_person_groups LIMIT 1").fetchone():
                keys = "(SELECT signature_hash FROM temp.changed_person_groups)"
                # Recompute every surviving member. Keep the pending IDs across a
                # crash or retry; a scoped update cannot silently lose these rows.
                conn.execute(f"INSERT OR IGNORE INTO {pending} SELECT grant_id FROM {maps} "
                             f"WHERE signature_hash IN {keys}")
                if ai.table_exists(conn, ai.DECISION_TABLE):
                    evidence.create_table(conn, evidence.QUARANTINED)
                    for row in conn.execute(f"SELECT * FROM {ai.DECISION_TABLE} WHERE signature_hash IN {keys}"):
                        evidence.archive_original(conn, row)
                for active in (ai.APPLIED_TABLE, ai.DECISION_TABLE, candidates, maps, signatures):
                    if ai.table_exists(conn, active):
                        conn.execute(f"DELETE FROM {active} WHERE signature_hash IN {keys}")
        conn.execute("RELEASE person_members")
    return pending
