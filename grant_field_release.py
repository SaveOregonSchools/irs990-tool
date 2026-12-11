"""Apply a sparse, validated field review to a previous staging release at read time."""
import sqlite3

from grant_field_stage import FIELDS, FOREIGN, ORGANIZATION, VERSION


def _attach(db, alias, path):
    db.execute(f"ATTACH ? AS {alias}", (path.resolve(strict=True).as_uri() + "?mode=ro",))


def _source_column(name):
    return 'g."' + name.replace('"', '""') + '"'


def open_review(base, prior, source, review):
    """Read the complete grant population with original, effective and matched fields separated.

    Only a missing correction falls back to the old value. Explicit NULLs clear
    moved fields and an empty chosen EIN reopens a link. No persistent views or
    tables are created in any of the source databases.
    """
    db = sqlite3.connect(base.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        _attach(db, "prior", prior)
        _attach(db, "raw", source)
        _attach(db, "review", review)
        if db.execute("SELECT version FROM review.metadata").fetchone()[0] != VERSION:
            raise ValueError("Unsupported grant field review")
        db.execute("""CREATE TEMP VIEW staged_payments AS
            SELECT b.id,coalesce(f.sig,b.sig) sig,b.yr,b.amount,
            CASE WHEN f.id IS NOT NULL THEN f.chosen
                 ELSE coalesce(nullif(m.chosen,''),b.recipient_ein) END recipient_ein
            FROM main.payment b LEFT JOIN prior.supervised_member m ON m.id=b.id
            LEFT JOIN review.effective f ON f.id=b.id""")
        columns = [r[1] for r in db.execute("PRAGMA raw.table_info(grants)")]
        fixed = []
        for col in FIELDS:
            fallback = f"g.{col}" if col in columns else "NULL"
            fixed.append(f"CASE WHEN f.id IS NULL THEN {fallback} ELSE f.{col} END AS {col}")
        untouched = [_source_column(c) for c in columns
                     if c not in (*FIELDS, "recipient_ein", "filed_payee_source")]
        line2 = "g.foreign_address_line2_txt" if "foreign_address_line2_txt" in columns else "NULL"
        db.execute(f"""CREATE TEMP VIEW staged_grants AS
            SELECT {', '.join(untouched + fixed)}, g.recipient_ein AS reported_recipient_ein,
                CASE WHEN f.id IS NULL THEN g.recipient_ein ELSE f.input_ein END AS recipient_ein,
                CASE WHEN (f.applied & {ORGANIZATION}) <> 0 THEN NULL
                    ELSE g.filed_payee_source END AS filed_payee_source,
                p.recipient_ein AS matched_recipient_ein, p.sig, p.yr, p.amount,
                coalesce(f.applied,0) AS correction_mask, f.reason AS review_reason,
                CASE WHEN (f.applied & {FOREIGN}) <> 0 OR
                     coalesce(trim(g.foreign_country_cd),'') <> '' OR
                     coalesce(trim(g.foreign_address_line1_txt),'') <> '' OR
                     coalesce(trim({line2}),'') <> '' OR
                     coalesce(trim(g.foreign_city_nm),'') <> '' OR
                     coalesce(trim(g.foreign_province_or_state_nm),'') <> '' OR
                     coalesce(trim(g.foreign_postal_cd),'') <> ''
                     THEN 1 ELSE 0 END AS foreign_review,
                coalesce(f.hold,0) AS review_hold
            FROM staged_payments p JOIN raw.grants g ON g.id=p.id
            LEFT JOIN review.effective f ON f.id=p.id""")
        db.execute("""CREATE TEMP VIEW domestic_match_inputs AS SELECT * FROM staged_grants
            WHERE foreign_review=0 AND review_hold=0""")
        db.execute("PRAGMA query_only=ON")
        return db
    except BaseException:
        db.close()
        raise
