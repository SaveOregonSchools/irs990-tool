"""Recognize filed attachment references and unnamed recipient groups without treating them as organizations."""

from functools import lru_cache, partial
import re
import grant_evidence_disclosures as disclosures


TABLE = "grant_recipient_nonspecific_label"
ATTACHMENT = "filed_attachment_reference"
GROUP = "filed_recipient_group"
FIRST_PASS_STATUS = "nonspecific_recipient"
SOURCE_POLICY = "nonfuzzy_v4_source_references"
PREVIOUS_POLICY = "nonfuzzy_v5_aggregate_disclosures"
ATTACHMENT_POLICY = "nonfuzzy_v6_attachment_labels"
FILED_EIN_POLICY = "nonfuzzy_v7_valid_reported_ein"
SELF_LINK_POLICY = "nonfuzzy_v8_no_self_links"
PRESERVE_POLICY = "nonfuzzy_v9_preserve_reported_ein"
LABEL_POLICIES = (SOURCE_POLICY, PREVIOUS_POLICY, ATTACHMENT_POLICY, FILED_EIN_POLICY, SELF_LINK_POLICY, PRESERVE_POLICY)
POLICY = "nonfuzzy_v10_national_name_guard"
NATIONAL_HOLD = "national_hold"

# Entire labels must describe a document, a list, or an unnamed group. Additional
# organization names and specific beneficiary descriptions remain available for matching.
DOCUMENT_WORDS = set("""
A AN AND AS ATTACH ATTACHED ATTACHMENT ATTACHMENTS AVAILABLE BREAKDOWN BY CHARITABLE CHARITIES
CHARITY CONTRIBUTION CONTRIBUTIONS DESCRIPTION DETAIL DETAILED DETAILS DISTRIBUTION DISTRIBUTIONS
DONATION DONATIONS DONEE DONEES EIN ENCLOSED ENTITIES EXHIBIT FILING FOLLOWING FOR FORM FOUNDATIONS
GIFT GIFTS GRANT GRANTEES GRANTS HEREIN IN INDIVIDUAL INDIVIDUALS INFORMATION ITEM ITEMS LIST LISTED
LISTING LISTINGS MADE MATCHING NAME NAMES NO NONPROFIT NONPROFITS NUMBER NUMBERS OF ON ORGANIZATION
ORGANIZATIONS OTHER PAGE PAGES PAID PART PDF PER PLEASE RECIPIENT RECIPIENTS REFER REPORT REQUEST
SCHED SCHEDULE SCHEDULES SCH SEE SEPARATE SHOWN STATEMENT STATEMENTS STATISTICAL SUPPORTING THE
THIS TO TOTAL TOTALS UPON VARIOUS WITH YEAR
""".split())
GROUP_NOUNS = set("AGENCIES BENEFICIARIES CHARITIES CHURCHES DONEES ENTITIES FAMILIES FOUNDATIONS GRANTEES GRANTS INDIVIDUALS NONPROFITS ORGANIZATIONS ORGS PATIENTS PERSONS RECIPIENTS SCHOOLS STUDENTS".split())
GROUP_WORDS = GROUP_NOUNS | set("""
A AND AMOUNT AMOUNTS AVAILABLE CAMPAIGN CHARITABLE CHARITY CONTRIBUTIONS DETAILS DIFFERENT DISABLED
DISTRIBUTIONS DONATIONS ELIGIBLE EXEMPT FOOD BANKS FOR INCOME LOW MEDICAL MISC NEEDY NON PROFIT
NOT OF ORGANIZED OTHER PER QUALIFIED RELIGIOUS REQUEST SCHOLARSHIP TAX THAN THE TO TOTAL UNDER
UPON VARIOUS MULTIPLE NUMEROUS SEVERAL LESS
""".split())
DOC_START = re.compile(r"^(?:(?:PLEASE )?(?:SEE|REFER TO|AS PER|PER) (?:THE )?(?:ATTACH(?:ED|MENTS?)?|ENCLOSED|SCHED(?:ULE)?S?|SCH|STATEMENTS?|LIST|DETAILS?)|(?:ATTACHED|ENCLOSED|DETAILED) (?:SCHEDULE|STATEMENT|LIST|DETAIL)|(?:SCHEDULE|STATEMENT|LIST) (?:ATTACHED|ENCLOSED|OF)|ATTACHMENTS?$)\b")
GROUP_START = {"VARIOUS", "MULTIPLE", "NUMEROUS", "SEVERAL"}
SIMPLE_GROUPS = {"PATIENTS", "INDIVIDUALS", "STUDENTS", "NEEDY PATIENTS", "ELIGIBLE PATIENTS", "SCHOLARSHIP RECIPIENTS"}
DONOR_REFERENCE = re.compile(r"^(?:PLEASE )?SEE ATTACHED INFORMATION FOR (.+)$")
CATEGORY_REFERENCE = re.compile(r"^SEE STATEMENT (?:[A-Z]|[0-9]+)\s*[-:]\s*ARTS (?:&|AND) CULTURE$")
STARTS = ("SEE", "REFER", "PLEASE", "AS ", "PER", "ATTACH", "ENCLOS", "DETAIL", "SCHED", "SCH ", "STATEMENT", "LIST ",
          "VARIOUS", "MULTIPLE", "NUMEROUS", "SEVERAL", "INDIVIDUAL", "PATIENT", "STUDENT", "NEEDY", "ELIGIBLE", "SCHOLARSHIP")


# Filing software sometimes joins "Name" to the schedule title or leaves
# its election, attachment number or e-file instruction in the payee field.
# Only complete headings count. Bare "Attached" and "Exhibit 3000" are
# real organizations. Never apply these expressions to a grant's purpose.
_REFERENCE_START = ("NAME", "ATTACHMENT", "STATEMENT", "SCHEDULE", "ADDENDUM",
                    "SEE ", "PLEASE ", "REFER ", "ELECTRONIC", "EFILE", "E-FILE")
_NUMBER = r"(?:NO |NUMBER )?(?:[A-Z]?[0-9]{1,4}[A-Z]?|[A-Z])"
_ELECTRONIC = r"(?:E ?FILE|E ?FILED|ELECTRONIC|ELECTRONICALLY (?:FILED|SUBMITTED))"
_REFERENCE = re.compile(
    rf"(?:NAMES? ?(?:SCHEDULE|LIST) ATTACHED|NAMES? SEE ATTACHED (?:SCHEDULE|LIST)(?: {_NUMBER})?|"
    rf"(?:ATTACHMENT|STATEMENT|SCHEDULE|ADDENDUM) {_NUMBER}(?: ATTACHED| AVAILABLE UPON REQUEST)?|"
    rf"(?:PLEASE )?(?:SEE|REFER TO) (?:THE )?(?:[0-9]+ ?[A-Z] (?:ELECTION |SUPPLEMENTAL )?STATEMENT|"
    rf"ELECTION STATEMENT|"
    rf"(?:SUPPLEMENTAL |{_ELECTRONIC} )?(?:ATTACHMENT|STATEMENT|SCHEDULE|EXHIBIT|ADDENDUM)|"
    rf"ATTACHED ADDENDUM)(?: {_NUMBER})?|"
    rf"{_ELECTRONIC} (?:ATTACHMENT|STATEMENT|SCHEDULE|ADDENDUM)(?: {_NUMBER})?|"
    rf"(?:PLEASE )?SEE (?:THE )?ADDENDUM FOR (?:ADD L INFO(?:RMATION)?|ADDITIONAL INFORMATION|"
    rf"(?:LIST OF )?(?:RECIPIENTS|GRANTS))|ADDENDUM ATTACHED|ATTACHMENT FILED ELECTRONICALLY|"
    rf"ELECTRONICALLY PRESENTED)"
)


def _attachment_reference(raw):
    if not raw.startswith(_REFERENCE_START):
        return False
    return bool(_REFERENCE.fullmatch(" ".join(re.findall(r"[A-Z0-9]+", raw))))


def _previous_reason(raw, donor_name):
    if not raw.startswith(STARTS):
        return ""
    if CATEGORY_REFERENCE.fullmatch(raw):
        return ATTACHMENT
    if donor_name and (owner := DONOR_REFERENCE.fullmatch(raw)):
        from resolve_grant_recipients import normalize_name

        if normalize_name(owner[1]) and normalize_name(owner[1]) == normalize_name(donor_name):
            return ATTACHMENT
    words = re.findall(r"[A-Z0-9]+", raw)
    cleaned = " ".join(words)
    if not words:
        return ""
    if DOC_START.match(cleaned) and all(w in DOCUMENT_WORDS or len(w) == 1 or w.isdecimal() for w in words):
        return ATTACHMENT
    if cleaned in SIMPLE_GROUPS:
        return GROUP
    if (words[0] in GROUP_START and (len(words) == 1 or GROUP_NOUNS.intersection(words))
            and all(w in GROUP_WORDS or w in {"501C3", "501", "C", "3"} or w.isdecimal() for w in words)):
        return GROUP
    return ""


@lru_cache(maxsize=32768)
def reason(label, donor_name="", *, new_only=False, since=None):
    """Filter migrations by their certified starting policy. new_only means since v4."""
    raw = (label or "").strip().upper()
    previous = _previous_reason(raw, donor_name)
    if previous:
        return "" if new_only or since in LABEL_POLICIES else previous
    category = disclosures.decisive_category(raw, donor_name)
    if category and since == PREVIOUS_POLICY:
        return ""
    if category in ("schedule_reference", "annual_grant_list"):
        return ATTACHMENT
    if category:
        return GROUP
    return ATTACHMENT if _attachment_reference(raw) else ""


def supplied_ein(reported, donor):
    from grant_ai_assist_v1 import digits9, usable_reported_ein

    ein = usable_reported_ein(reported)
    return ein if ein != digits9(donor) else ""


def exists(conn):
    return conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None


def labels(conn, *, new_only=False, since=None):
    classify = partial(reason, new_only=new_only, since=since) if new_only or since else reason
    for label, in conn.execute("SELECT DISTINCT recipient_reported_name FROM main.grant_recipient_resolved ORDER BY recipient_reported_name"):
        finding = classify(label)
        if finding:
            yield label, "", finding
            continue
        raw = (label or "").strip().upper()
        if DONOR_REFERENCE.fullmatch(raw) or disclosures.donor_heading(raw):
            for donor, in conn.execute("SELECT DISTINCT grantor_name FROM main.grant_recipient_resolved WHERE recipient_reported_name=?", (label,)):
                finding = classify(label, donor)
                if finding:
                    yield label, donor, finding


def reviewed_ids(conn, *, new_only=False, since=None):
    """Use the recipient-name index to revisit older outputs when upgrading the resolver policy."""
    for label, donor, _ in labels(conn, new_only=new_only, since=since):
        yield from (r[0] for r in conn.execute("SELECT grant_id FROM main.grant_recipient_resolved WHERE recipient_reported_name=? AND (?='' OR grantor_name=?)", (label, donor, donor)))


def refresh_catalog(conn):
    columns = {r[1] for r in conn.execute("PRAGMA main.table_info(grant_recipient_resolved)")}
    if not {"recipient_reported_name", "recipient_reported_ein", "grantor_ein", "grantor_name"}.issubset(columns):
        return False
    current = {(label,donor):finding for label,donor,finding in labels(conn)}
    if not exists(conn):
        if not current:
            return False
        conn.execute(f"CREATE TABLE {TABLE}(label TEXT, donor_name TEXT, reason TEXT NOT NULL, PRIMARY KEY(label,donor_name)) WITHOUT ROWID")
    previous = {(label,donor):finding for label,donor,finding in conn.execute(f"SELECT label,donor_name,reason FROM {TABLE}")}
    conn.executemany(f"DELETE FROM {TABLE} WHERE label=? AND donor_name=?", previous.keys() - current.keys())
    conn.executemany(f"INSERT OR REPLACE INTO {TABLE} VALUES (?,?,?)", ((*key,finding) for key,finding in current.items() if previous.get(key) != finding))
    return True


def join(base):
    return (f" LEFT JOIN {TABLE} AS recipient_label ON recipient_label.label={base}.recipient_reported_name"
            f" AND (recipient_label.donor_name='' OR recipient_label.donor_name={base}.grantor_name) ")


def verify_catalog(conn):
    if exists(conn) and set(map(tuple,conn.execute(f"SELECT label,donor_name,reason FROM {TABLE}"))) != set(labels(conn)):
        raise ValueError("The recipient-label catalog differs from the filed descriptions in this release.")


def guard_sql(base, normal):
    from grant_ai_assist_v1 import PLACEHOLDER_EINS

    reported = f"coalesce({base}.recipient_reported_ein,'')"
    # The resolver stores the nine digits already normalized. Keep an independently
    # reported EIN only when the selected EIN agrees and it is neither the donor nor a placeholder.
    rejected = ",".join("'" + v + "'" for v in sorted(PLACEHOLDER_EINS))
    permitted = (f"length({reported})=9 AND {reported} NOT GLOB '*[^0-9]*' AND substr({reported},1,2)<>'00' "
                 f"AND {reported} NOT IN ({rejected}) AND {reported}<>coalesce({base}.grantor_ein,'') "
                 f"AND {reported}=coalesce(({normal['ein']}),'')")
    holds = f"recipient_label.label IS NOT NULL AND NOT ({permitted})"
    empty = {"source":"recipient_label.reason","ein":"''","name":"''","confidence":"0.0"}
    return {k:f"CASE WHEN {holds} THEN {empty[k]} ELSE ({expression}) END" for k,expression in normal.items()}
