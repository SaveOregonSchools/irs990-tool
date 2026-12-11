"""Preserve explicit paid-recipient fields used to determine NGO matching eligibility."""
import hashlib
import json


STATUS = "filed_payee_review"
NO_NAME = "no_named_payee"
PERSON_TAGS = ("RecipientPersonNm", "RecipientPersonName", "PersonNm")
COLUMNS = ("filed_payee_source", "recipient_person_nm", "filed_payee_group", "filed_payee_ordinal")
SCHEMA = [(name, "INTEGER" if name == "filed_payee_ordinal" else "TEXT") for name in COLUMNS]


def group_evidence(group, row, ordinal):
    """Record the source tag and ordinal for an explicitly named person or an unidentified payee."""
    source = person = None
    for child in group:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag in PERSON_TAGS:
            person = " ".join(s.strip() for s in child.itertext() if s.strip())
            if person:
                source = tag
                break
    has_org = any((row.get(c) or "").strip() for c in
                  ("recipient_ein", "business_name_line1_txt", "business_name_line2_txt"))
    if not person and has_org:
        return {}
    return dict(filed_payee_source=source or NO_NAME, recipient_person_nm=person or None,
                filed_payee_group=group.tag.rsplit("}", 1)[-1], filed_payee_ordinal=ordinal)


def available(conn):
    columns = {r[1] for r in conn.execute("PRAGMA main.table_info(grants)")}
    if not columns.intersection(COLUMNS):
        return False
    if not columns.issuperset(COLUMNS):
        raise ValueError("The raw grant table has an incomplete filed-payee schema.")
    return True


def person_only_sql(alias):
    """SQLite TRIM defaults to ASCII space. Match Python strip even on tabs and NBSP."""
    if alias not in ("g", "person_payee"):
        raise ValueError("Invalid grant alias")
    whitespace = "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)"
    def trimmed(name):
        return f"trim(coalesce({alias}.{name},''),{whitespace})"
    return (f"({trimmed('recipient_person_nm')}<>'' AND {trimmed('business_name_line1_txt')}='' "
            f"AND {trimmed('business_name_line2_txt')}='')")


def snapshot(conn):
    """Bind sparse field evidence separately from older raw-grant fingerprints."""
    if not available(conn):
        return {}, None
    held = {}
    digest = hashlib.sha256()
    observed = False
    for row in conn.execute("""SELECT id,filing_id,filed_payee_ordinal,filed_payee_group,filed_payee_source,
            recipient_person_nm,recipient_ein,business_name_line1_txt,business_name_line2_txt
            FROM main.grants WHERE filed_payee_source IS NOT NULL ORDER BY id"""):
        gid, filing_id, ordinal, group, source, person, ein, first, second = row
        has_org = any((value or "").strip() for value in (ein, first, second))
        if (not filing_id or type(ordinal) is not int or ordinal < 1 or not group
                or source not in (*PERSON_TAGS, NO_NAME)
                or (source == NO_NAME and (person or has_org))
                or (source != NO_NAME and not (person or "").strip())):
            raise ValueError(f"Invalid filed recipient evidence for grant {gid}.")
        if not has_org:
            held[gid] = "filed_person_name_only" if person else "filed_payee_unidentified"
        digest.update(json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":")).encode("utf8"))
        digest.update(b"\n")
        observed = True
    return held, digest.hexdigest() if observed else None


def verify_clear(conn, resolved, *, mapping=None, applied=None):
    if not available(conn) or not conn.execute(
        "SELECT 1 FROM main.grants WHERE filed_payee_source IS NOT NULL LIMIT 1"
    ).fetchone():
        return
    bad = ["r.grant_id IS NULL", "r.match_status IS NOT ?", "coalesce(r.resolved_ein,'')<>''"]
    for table in (mapping, applied):
        if table:
            bad.append(f"EXISTS (SELECT 1 FROM {table} m WHERE m.grant_id=g.id)")
    row = conn.execute(f"""SELECT g.id FROM main.grants g LEFT JOIN {resolved} r ON r.grant_id=g.id
        WHERE g.filed_payee_source IS NOT NULL AND trim(coalesce(g.recipient_ein,''))=''
        AND trim(coalesce(g.business_name_line1_txt,''))='' AND trim(coalesce(g.business_name_line2_txt,''))=''
        AND ({' OR '.join(bad)}) LIMIT 1""", (STATUS,)).fetchone()
    if row is not None:
        raise ValueError(f"Filed payee {row[0]} lacks the required organization matching hold.")
