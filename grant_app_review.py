"""Opt-in canonical grant views for a paired, immutable monthly release.

Never inherit a production match, score or reviewer explanation when the
staged payment is open. The main schema still exposes exactly what was filed.
"""
import json

from release_bundle import stamp


def _column(name):
    return '"' + name.replace('"', '""') + '"'


def attach_review(db, source, review):
    """Fail closed before serving a request from an unrelated or partial release."""
    if not review.is_file() or review.samefile(source):
        raise ValueError("Missing or invalid monthly grant review database")
    stamp(review)
    db.execute("ATTACH DATABASE ? AS grant_review", (review.as_uri() + "?mode=ro&immutable=1",))
    meta = db.execute("SELECT version,main_stamp,complete FROM grant_review.metadata LIMIT 2").fetchall()
    if (len(meta) != 1 or meta[0][0] != "monthly-grant-fields-1" or meta[0][2] != 1
            or json.loads(meta[0][1]) != stamp(source)):
        raise ValueError("The monthly grant review is incomplete or belongs to another IRS release")
    _payment_views(db)
    _stats(db)
    db.execute("PRAGMA query_only=ON")
    # SQLite defers resolving view columns until they are read.
    db.execute("SELECT * FROM temp.grants_compat_v1 LIMIT 0")
    db.execute("SELECT * FROM temp.app_data_stats LIMIT 0")


def _payment_views(db):
    from grant_field_stage import FIELDS, ORGANIZATION

    raw = [r[1] for r in db.execute("PRAGMA main.table_info(grants)")]
    original_line2 = ("coalesce(g.us_address_line2_txt,g.foreign_address_line2_txt)"
                      if "foreign_address_line2_txt" in raw else "g.us_address_line2_txt")
    cols = ["g." + _column(c) for c in raw
            if c not in (*FIELDS, "recipient_ein", "filed_payee_source")]
    for name in FIELDS:
        fallback = f"g.{name}" if name in raw else "NULL"
        cols.append(f"CASE WHEN e.id IS NULL THEN {fallback} ELSE e.{name} END AS {name}")
    # A direct reference to payment.recipient_ein (without coalesce) lets
    # SQLite push incoming searches through to the sidecar's recipient index.
    db.execute(f"""CREATE TEMP VIEW grants AS
        SELECT {', '.join(cols)},
            CASE WHEN e.id IS NULL THEN g.recipient_ein ELSE e.input_ein END recipient_ein,
            CASE WHEN (e.applied & {ORGANIZATION})=0 OR e.id IS NULL
                 THEN g.filed_payee_source END filed_payee_source,
            g.recipient_ein reported_recipient_ein,
            trim(coalesce(g.business_name_line1_txt,'')||' '||coalesce(g.business_name_line2_txt,'')) reported_name,
            coalesce(g.us_address_line1_txt,g.foreign_address_line1_txt) original_address1,
            {original_line2} original_address2,
            p.recipient_ein matched_recipient_ein,p.recipient_name matched_recipient_name,
            p.grantor_ein,p.yr,p.amount,p.method,p.confidence,p.pending,coalesce(e.applied,0) correction_mask,
            CASE WHEN e.applied & {ORGANIZATION} THEN g.recipient_person_nm END reported_person_field,
            e.reason review_reason,coalesce(e.hold,0) review_hold
        FROM grant_review.payment p JOIN main.grants g ON g.id=p.id AND g.filing_id=p.filing_id
        LEFT JOIN grant_review.effective e ON e.id=p.id""")
    db.execute("""CREATE TEMP VIEW grant_recipient_resolved_plus_ai_v1 AS
        SELECT id grant_id,filing_id,grantor_ein,filer_name grantor_name,yr tax_year,
            reported_recipient_ein recipient_reported_ein,reported_name recipient_reported_name,
            trim(coalesce(business_name_line1_txt,'')||' '||coalesce(business_name_line2_txt,'')) effective_recipient_name,
            recipient_ein effective_input_ein,coalesce(us_city_nm,foreign_city_nm) recipient_city,
            coalesce(us_state_abbreviation_cd,foreign_province_or_state_nm) recipient_state,
            coalesce(us_zip_cd,foreign_postal_cd) recipient_zip,
            coalesce(us_address_line1_txt,foreign_address_line1_txt) effective_recipient_address1,
            coalesce(us_address_line2_txt,foreign_address_line2_txt) effective_recipient_address2,
            foreign_country_cd,cash_grant_amt cash_amount,non_cash_assistance_amt noncash_amount,
            amount total_amount,purpose_of_grant_txt purpose,
            matched_recipient_ein resolved_ein,matched_recipient_name resolved_org_name,
            matched_recipient_ein final_resolved_ein,matched_recipient_name final_resolved_org_name,
            method final_match_source,confidence final_confidence,
            CASE WHEN matched_recipient_ein='' THEN 'unresolved' ELSE 'linked' END match_status,
            method match_method,confidence,NULL name_score,NULL address_score,
            CASE WHEN pending OR (review_hold AND matched_recipient_ein='') THEN review_reason END warning_flags,
            name_routing,address_routing,review_reason,review_hold,correction_mask,pending,reported_person_field,
            original_address1,original_address2
        FROM temp.grants""")
    db.execute("""CREATE TEMP VIEW grant_recipient_resolved AS
        SELECT * FROM temp.grant_recipient_resolved_plus_ai_v1""")
    # Preserve the nine-column public view. Exact-name searches can also
    # address individual reviewed payments in very large grant filings.
    db.execute("""CREATE TEMP VIEW grant_search_rows AS
        SELECT grant_id,filing_id,final_resolved_ein recipient_ein,
            coalesce(nullif(final_resolved_org_name,''),effective_recipient_name) recipient_name,
            recipient_city city,recipient_state state,
            coalesce(nullif(trim(foreign_country_cd),''), CASE WHEN trim(recipient_state)<>'' THEN 'US' END) country,
            cash_amount,noncash_amount,purpose
        FROM temp.grant_recipient_resolved_plus_ai_v1""")
    db.execute("""CREATE TEMP VIEW grants_compat_v1 AS
        SELECT filing_id,recipient_ein,recipient_name,city,state,country,cash_amount,noncash_amount,purpose
        FROM temp.grant_search_rows""")


def _stats(db):
    # Never present the previous run's model decisions and unresolved counts
    # as if they were statistics from the corrected payment snapshot.
    prior = ""
    if db.execute("SELECT 1 FROM main.sqlite_schema WHERE name='app_data_stats'").fetchone():
        prior = """SELECT section,metric,bucket,count,signatures,grants_represented,total_amount,
            pct_of_grants,pct_of_section,notes,updated_at FROM main.app_data_stats
            WHERE section IN ('database','filings') UNION ALL """
    db.execute(f"""CREATE TEMP VIEW app_data_stats AS {prior}
        SELECT 'raw_grants' section,'total_grants' metric,'canonical' bucket,grants count,
          NULL signatures,grants grants_represented,dollars total_amount,100 pct_of_grants,
          NULL pct_of_section,'Canonical payments after field review' notes,created updated_at
          FROM grant_review.summary
        UNION ALL
        SELECT 'grant_match_summary','enhanced_grant_outcomes','enhanced_match',linked,NULL,
          linked,linked_dollars,round(100.0*linked/nullif(grants,0),2),NULL,
          'Linked canonical payments after field review',created FROM grant_review.summary
        UNION ALL
        SELECT 'grant_match_summary','enhanced_grant_outcomes','no_match',grants-linked,NULL,
          grants-linked,dollars-linked_dollars,round(100.0*(grants-linked)/nullif(grants,0),2),
          NULL,'Unlinked canonical payments after field review',created FROM grant_review.summary""")
    db.execute("""CREATE TEMP VIEW app_data_stats_meta AS
        SELECT 'refreshed_at' key,created value FROM grant_review.summary""")
