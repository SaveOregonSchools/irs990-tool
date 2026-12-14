"""Read one certified parent graph, with its entire grant layer replaced."""

import hashlib
import json
import sqlite3
from pathlib import Path

from release_bundle import stamp

VERSION = "reviewed-grant-graph-1"
REVIEW_VERSION = "monthly-grant-fields-1"
PROVENANCE = "grant_review.payment"


def scoreable_method_sql(column):
    """Keep unverified filed identifiers visible without treating them as corroborated."""
    return (f"COALESCE({column},'') NOT IN "
            "('','unknown','reported_ein_from_filing_unverified','rule:reported_ein_from_filing_unverified')")


def _grant_edge_id(grant_id, source, key):
    content = "\x1f".join([PROVENANCE, str(grant_id), "grant_paid", source, key])
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _attach(db, path, alias, expected):
    path = Path(path).resolve(strict=True)
    if stamp(path) != expected:
        raise RuntimeError(f"Stale {alias} for reviewed risk graph")
    db.execute(f"ATTACH ? AS {alias}", (path.as_uri() + "?mode=ro",))
    if stamp(path) != expected:
        raise RuntimeError(f"Changed {alias} while opening reviewed risk graph")


def bind(db: sqlite3.Connection, review, parent=None):
    """Require both halves of the opt-in and validate each immutable dependency."""
    present = db.execute("SELECT 1 FROM main.sqlite_master WHERE name='risk_graph_review' AND type='table'").fetchone()
    if not present and not review:
        return
    if not present or not review:
        raise RuntimeError("Reviewed grants and their risk graph must be selected together.")
    rows = db.execute("SELECT version,inputs FROM main.risk_graph_review LIMIT 2").fetchall()
    if len(rows) != 1 or rows[0][0] != VERSION:
        raise RuntimeError("Unrecognized reviewed risk graph")
    try:
        inputs = json.loads(rows[0][1])
        _attach(db, review, "grant_review", inputs["payment_stamp"])
        _attach(db, parent or inputs["graph"], "raw_graph", inputs["graph_stamp"])
        _attach(db, inputs["source"], "raw_main", inputs["source_stamp"])
        [(version, source, ready)] = db.execute(
            "SELECT version,main_stamp,complete FROM grant_review.metadata LIMIT 2").fetchall()
        if version != REVIEW_VERSION or json.loads(source) != inputs["source_stamp"] or ready != 1:
            raise RuntimeError("Mismatched or incomplete grant review")
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("Invalid reviewed graph bindings") from exc
    db.create_function("grant_edge_id", 3, _grant_edge_id, deterministic=True)
    db.executescript(PROJECTION)


# Organization targets may also occur in Schedule R. Preserve all unrelated
# targets and take the replacement degree for *both* types of organization edge.
# Direct column projections on source and target allow indexed reverse lookup.
PROJECTION = f"""
CREATE TEMP VIEW risk_network_filing_state AS SELECT * FROM raw_graph.risk_network_filing_state;
CREATE TEMP VIEW risk_network_node_stats AS
    SELECT * FROM raw_graph.risk_network_node_stats
    WHERE target_type NOT IN ('organization','organization_name') OR target_key LIKE 'schedr-name:%'
    UNION ALL SELECT * FROM main.review_nodes;

CREATE TEMP VIEW review_payment_edges AS
    SELECT grant_edge_id(p.id,p.grantor_ein,n.target_key) AS edge_id,
           p.grantor_ein AS source_ein, g.filer_name AS source_name, n.target_key,
           n.target_type, p.recipient_ein AS target_ein, p.recipient_name AS target_name,
           'grant_paid' AS edge_type, 'outgoing' AS direction, p.filing_id, p.yr AS tax_year,
           f.period_end, p.amount, g.cash_grant_amt AS cash_amount,
           g.non_cash_assistance_amt AS noncash_amount, 'grant_cash_plus_noncash' AS amount_kind,
           'grant_review.payment' AS provenance_table, cast(p.id AS TEXT) AS provenance_row_id,
           p.confidence,
           'grant_review:' || coalesce(p.method,'unconfirmed') AS confidence_basis,
           CASE WHEN p.recipient_ein<>'' AND p.grantor_ein<>p.recipient_ein AND p.pending=0
                 AND {scoreable_method_sql('p.method')}
                 AND (p.confidence IS NULL OR p.confidence>=v.min_score) THEN 1 ELSE 0 END AS is_scored,
           n.distinct_org_count AS hub_degree, 0 AS hub_suppressed,
           json_object('match_status',p.method,'pending',p.pending,
                      'recipient_reported_ein',g.recipient_ein,
                      'recipient_reported_name',trim(coalesce(g.business_name_line1_txt,'') || ' ' ||
                                                    coalesce(g.business_name_line2_txt,'')),
                      'purpose',g.purpose_of_grant_txt,'review_reason',e.reason,
                      'corrections',coalesce(e.applied,0)) AS attributes_json,
           v.built_at
    FROM grant_review.payment p
    LEFT JOIN main.unlinked u ON u.id=p.id AND p.recipient_ein=''
    CROSS JOIN main.review_nodes n ON n.target_key=CASE WHEN p.recipient_ein<>''
        THEN 'ein:' || p.recipient_ein ELSE u.target_key END
    CROSS JOIN raw_main.grants g ON g.id=p.id AND g.filing_id=p.filing_id
    CROSS JOIN raw_graph.risk_network_filing_state f ON f.filing_id=p.filing_id
    LEFT JOIN grant_review.effective e ON e.id=p.id
    CROSS JOIN main.risk_graph_review v;

CREATE TEMP VIEW risk_network_edge AS
    SELECT b.edge_id,b.source_ein,b.source_name,b.target_key,b.target_type,b.target_ein,
           b.target_name,b.edge_type,b.direction,b.filing_id,b.tax_year,b.period_end,
           b.amount,b.cash_amount,b.noncash_amount,b.amount_kind,b.provenance_table,
           b.provenance_row_id,b.confidence,b.confidence_basis,b.is_scored,
           coalesce(n.distinct_org_count,b.hub_degree) AS hub_degree,b.hub_suppressed,
           b.attributes_json,b.built_at
    FROM raw_graph.risk_network_edge b LEFT JOIN main.review_nodes n
        ON b.target_type='organization' AND n.target_key=b.target_key
    WHERE b.edge_type<>'grant_paid'
    UNION ALL SELECT * FROM review_payment_edges;
"""
