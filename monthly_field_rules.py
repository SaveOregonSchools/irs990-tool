"""Payment-level, source-preserving corrections installed before monthly matching.

Historical exceptions remain scoped to the same imported payment. New evidence can
reopen a decision. A matching postal address alone never changes an EIN.
"""
from collections import defaultdict
from contextlib import closing
import csv
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from grant_field_stage import (
    FIELDS, FOREIGN, ORGANIZATION, ROUTE_ADDRESS, ROUTE_NAME, SHIFT, effective_signature,
    foreign_choice, prepare_payee,
)
from grant_evidence_keys import site
from grant_reported_ein import valid_ein
from grant_nonspecific_recipients import reason as aggregate
from monthly_grant_fields import VERSION, RULESET, attach
from release_bundle import require, stamp, digest
from risk_network_changes import Reserve

TABLE = "grant_monthly_fields"
STATUS = "monthly_field_review"
PERSON = re.compile(r"^(?:I|IND|INDIVIDUALS?|PERSONS?)$|\b(?:STUDENT|SCHOLARSHIP RECIPIENT)\b", re.I)
ORG = re.compile(r"\b(?:INC|FOUNDATION|CHURCH|SCHOOL|UNIVERSITY|ASSOCIATION|COLLEGE|HOSPITAL|SOCIETY|CENTER|LIBRARY|MUSEUM|TRUST|INSTITUTE|MINISTRIES|CHARITIES|COMMUNITY|COUNCIL|FUND)\b")
MULTIPLE = re.compile(r"\b(?:SEE ATTACH\w*|ATTACHED|VARIOUS|MULTIPLE RECIPIENTS|ANONYMOUS|WITHHELD)\b")
LOCAL = ("foreign_country_cd", "foreign_address_line1_txt", "foreign_address_line2_txt",
         "foreign_city_nm", "foreign_postal_cd", "foreign_province_or_state_nm")


def key(value):
    return " ".join(re.findall(r"[^\W_]+", (value or "").upper().replace("&", " AND ").replace("'", "")))


def site_key(row):
    if any(row.get(c) for c in LOCAL):
        country, street, city, postal = (key(row.get(c)) for c in
            ("foreign_country_cd", "foreign_address_line1_txt", "foreign_city_nm", "foreign_postal_cd"))
        line2 = key(row.get("foreign_address_line2_txt"))
        if country and street and city and len(street) >= 5 and street not in {"UNKNOWN", "WITHHELD", "NOT APPLICABLE"}:
            return "|".join(("foreign", country, city, street, line2, postal))
        return ""
    return site(row.get("us_address_line1_txt"), row.get("us_address_line2_txt"), row.get("us_city_nm"),
                row.get("us_state_abbreviation_cd"), row.get("us_zip_cd"))


def description(g):
    row = prepare_payee(g, route_name=True, route_address=True)
    flags = (FOREIGN if any(g.get(k) for k in LOCAL) else 0)
    flags |= ROUTE_NAME if row["name_routing"] else 0
    flags |= ROUTE_ADDRESS if row["address_routing"] else 0
    label = key(" ".join(filter(None, (row.get("business_name_line1_txt"),row.get("business_name_line2_txt")))))
    if not label and row.get("recipient_person_nm"):
        label = key(row["recipient_person_nm"])
    return row, flags, label, site_key(row)


def owner_index(c, wanted, bmf_dir):
    """Collect full legal names and explicit aliases, retaining competing owners."""
    found = defaultdict(dict)
    if not wanted:
        return found
    names = {pair[0] for pair in wanted}
    def add(name, address, eid, ref, year):
        if (name, address) in wanted and valid_ein(eid):
            current = found[name,address].get(eid)
            if not current or (year,ref) < current:
                found[name,address][eid] = year,ref

    # Use both lines when the importer supplied a full legal name. Do not
    # reduce it to the first line of an affiliated foundation or endowment.
    has = c.execute("SELECT 1 FROM sqlite_schema WHERE name='grant_filer_name_source'").fetchone()
    names_sql = "coalesce(n.legal_name,r.org_name),coalesce(n.dba_name,r.dba_name)" if has else "r.org_name,r.dba_name"
    join = "LEFT JOIN grant_filer_name_source n ON n.filing_id=r.filing_id AND n.ein=r.ein" if has else ""
    for r in c.execute(f"""SELECT {names_sql},r.ein,r.filing_id,r.tax_year,
            r.us_address_line1,r.us_address_line2,r.city,r.state,r.zip,
            r.foreign_address_line1,r.foreign_city,r.foreign_postal_code,r.foreign_country
            FROM returns r {join} JOIN canonical_by_ein_year y ON y.filing_id=r.filing_id"""):
        active = {key(r[0]),key(r[1])} & names
        if not active:
            continue
        place = (site_key(dict(foreign_address_line1_txt=r[10],foreign_city_nm=r[11],
                               foreign_postal_cd=r[12],foreign_country_cd=r[13]))
                 if r[13] else site(*r[5:10]))
        if place:
            for label in active:
                add(label, place, r[2], r[3], int(r[4] or 0))
    for file in sorted(Path(bmf_dir).glob("eo[1-4].csv")):
        with file.open(encoding="utf-8-sig", newline="") as src:
            rows = csv.DictReader(src)
            for row in rows:
                label = key(row["NAME"])
                if label not in names or row["STATUS"] != "01":
                    continue
                address = site(row["STREET"], "", row["CITY"], row["STATE"], row["ZIP"])
                if address:
                    add(label, address, row["EIN"], file.name+"#"+str(rows.line_num),
                        int((row.get("RULING") or "")[:4] or 0))
    return found


def assess(g, owners, *, previous="", neighbors=()):
    row, flags, label, location = description(g)
    filed, donor = valid_ein(g["recipient_ein"]), g["filer_ein"]
    person = bool(g.get("recipient_person_nm") and not g.get("business_name_line1_txt") and not g.get("business_name_line2_txt"))
    status = g.get("recipient_foundation_status") or g.get("ircsection_desc") or ""
    individual = bool(PERSON.search(status.strip()) or (row.get("name_routing") and
                      "SCHOLARSHIP" in key(g.get("purpose_of_grant_txt")) and not ORG.search(label)))
    nonspecific = not label or MULTIPLE.search(label) or aggregate(label, g.get("filer_name") or "")
    evidence = owners.get((label,location),{}) if location and len(label.replace(" ","")) >= 5 else {}
    admissible = {eid for eid,(year,_) in evidence.items() if year<=g["yr"] and eid != donor}
    owner = next(iter(admissible)) if len(admissible)==1 and len(evidence)==1 else ""
    displaced = bool(filed and owner and filed!=owner and owner in neighbors)
    if not (flags or person or displaced or individual or nonspecific or (filed and filed==donor)):
        return None
    requested = flags | (ORGANIZATION if person else 0) | (SHIFT if displaced else 0)
    chosen = ""
    if individual or nonspecific:
        why = "individual_or_beneficiary" if individual else "aggregate_or_unnamed"
    elif displaced:
        # A repeated neighbouring EIN is a lead. Never shift money or approve
        # a correction without the independent sequence review.
        why = "suspected_displaced_ein"
        row["recipient_ein"] = None
        flags |= SHIFT
    elif filed and filed == donor:
        row["recipient_ein"] = None
        why = "grantor_ein"
    elif person and not owner:
        why = "person_field_unconfirmed"
    elif len(evidence)>1:
        why = "competing_owners"
    elif filed and owner and filed != owner:
        why = "contradictory_owner"
    elif not owner:
        why = "foreign_unconfirmed" if flags & FOREIGN else "unconfirmed_recipient"
    else:
        chosen = (foreign_choice(donor, filed, owners_at_site=[owner]) if flags & FOREIGN else owner)
        why = "exact_legal_name_and_site"
        if person:
            row = prepare_payee(g, organization=True, route_address=True)
            flags |= ORGANIZATION
    return dict(row=row, chosen=chosen, requested=requested, applied=flags, reason=why,
                hold=int(not chosen or bool(flags & FOREIGN)), evidence=evidence, previous=previous)


def installed(c):
    return bool(c.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?", (TABLE,)).fetchone())


def policy_rows(c):
    if installed(c):
        yield from c.execute(f"SELECT id,sig,chosen,hold,reason FROM main.{TABLE} ORDER BY id")


def policy_digest(c):
    if not installed(c):
        return None
    digestor = hashlib.sha256()
    for gid,sig,ein,hold,reason in policy_rows(c):
        digestor.update(f"{gid}:{sig.hex()}:{ein}:{hold}:{reason}\n".encode())
    return digestor.hexdigest()


def local_result(row, corrected, *, filed_reason=""):
    """An independently reviewed row bypasses domestic scoring, including prior AI fallback.

    The authoritative choice stays in the payment projection. Do not infer it
    again or feed a supervised outcome back into its own training evidence.
    """
    import resolve_grant_recipients as r
    cash, other = row["cash_grant_amt"], row["non_cash_assistance_amt"]
    return r.MatchResult(
        grant_id=row["grant_id"], filing_id=row["filing_id"], grantor_ein=row["grantor_ein"],
        grantor_name=row["grantor_name"], tax_year=row["tax_year"], return_type=row["return_type"],
        recipient_reported_ein=valid_ein(row["recipient_ein"]),
        recipient_reported_name=r.join_name(corrected["business_name_line1_txt"],corrected["business_name_line2_txt"]),
        recipient_city=corrected["us_city_nm"] or corrected["foreign_city_nm"] or "",
        recipient_state=row["recipient_state"] or "", recipient_zip=r.zip5(row["recipient_zip"]),
        cash_amount=cash, noncash_amount=other,total_amount=float(cash or 0)+float(other or 0),
        purpose=r.clean_text(row["purpose_of_grant_txt"]),resolved_ein="",resolved_org_name="",
        resolved_city="",resolved_state="",resolved_zip="",resolved_filing_id="",
        match_status=r.grant_filed_payees.STATUS if filed_reason else STATUS,
        match_method=corrected["reason"],confidence=0.0,name_score=0.0,address_score=0.0,
        warning_flags=STATUS,candidate_count=0,processed_at=r.now_stamp())


def require_private(main, previous, index, directory):
    main = Path(main)
    require(main.parent.resolve() == Path(directory).resolve() and main.name == "main.db"
            and not main.is_symlink() and main.stat().st_nlink == 1 and not main.samefile(previous)
            and not main.samefile(index), "Field corrections require the monthly private main copy")
    with closing(sqlite3.connect(Path(index).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        version, bound, ready, rules = db.execute(
            "SELECT version,main_stamp,complete,rule_version FROM metadata").fetchone()
        require(ready==1 and version==VERSION and rules==RULESET and json.loads(bound)==stamp(previous),
                "Mismatched field release or rule version")


def _prepare_targets(c):
    # A new canonical return replaces every grant on its predecessor. Keep the
    # original payments in grants and omit superseded rows from the projection.
    c.execute("CREATE TEMP TABLE changed_filing(id TEXT PRIMARY KEY) WITHOUT ROWID")
    c.execute("""INSERT INTO changed_filing SELECT y.filing_id FROM canonical_by_ein_year y
        LEFT JOIN old.canonical_by_ein_year p ON p.ein=y.ein AND p.tax_year=y.tax_year
        WHERE y.filing_id IS NOT p.filing_id""")
    c.execute("CREATE TEMP TABLE target(id INTEGER PRIMARY KEY)")
    c.execute("""INSERT INTO target SELECT g.id FROM changed_filing y CROSS JOIN grants g ON g.filing_id=y.id""")
    c.execute("""INSERT OR IGNORE INTO target SELECT id FROM grant_monthly_fields WHERE actor='monthly'""")
    c.execute("""INSERT OR IGNORE INTO target SELECT g.id FROM grants g CROSS JOIN past.payment p ON p.id=g.id
        JOIN canonical_by_ein_year y ON y.filing_id=g.filing_id
        WHERE g.filed_payee_source IS NOT NULL AND g.recipient_person_nm IS NOT NULL
        AND coalesce(g.business_name_line1_txt,'')='' AND coalesce(g.business_name_line2_txt,'')=''
        AND p.recipient_ein='' AND NOT EXISTS (SELECT 1 FROM past.effective f WHERE f.id=g.id)""")
    c.execute("""DELETE FROM target WHERE id IN (SELECT id FROM past.effective WHERE actor<>'monthly')""")


def _inputs(c):
    return c.execute("""SELECT g.*,y.tax_year yr,p.recipient_ein previous,p.sig prior_sig,
             (p.id IS NOT NULL AND f.id IS NULL) AS historic_person
        FROM target t CROSS JOIN grants g ON g.id=t.id
        CROSS JOIN canonical_by_ein_year y ON y.filing_id=g.filing_id
        LEFT JOIN past.payment p ON p.id=g.id LEFT JOIN past.effective f ON f.id=g.id ORDER BY t.id""")


def install(main, previous, index, bmf_dir, directory, min_free_gib=200):
    """Run after the full append and canonical refresh, before the first-pass resolver."""
    require_private(main, previous, index, directory)
    reserve = Reserve(Path(directory),min_free_gib)
    inputs = [stamp(previous), stamp(index)]
    with closing(sqlite3.connect(Path(main).resolve().as_uri()+"?mode=rw",uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.set_progress_handler(reserve.progress, 500000)
        attach(c,"old",previous)
        attach(c,"past",index)
        c.execute("BEGIN IMMEDIATE")
        for table in ("grant_monthly_fields","grant_monthly_ledger"):
            c.execute(f"DROP TABLE IF EXISTS main.{table}")
        c.execute("""CREATE TABLE grant_monthly_fields AS SELECT f.* FROM past.effective f
          CROSS JOIN grants g ON g.id=f.id AND g.filing_id=f.filing
          CROSS JOIN canonical_by_ein_year y ON y.filing_id=g.filing_id""")
        c.execute("CREATE UNIQUE INDEX grant_monthly_id ON grant_monthly_fields(id)")
        c.execute("""CREATE TABLE grant_monthly_ledger AS SELECT l.* FROM past.ledger l
                     JOIN grant_monthly_fields f ON f.id=l.id""")
        c.execute("CREATE UNIQUE INDEX grant_monthly_proof ON grant_monthly_ledger(id)")
        _prepare_targets(c)
        wanted = set()
        for g in _inputs(c):
            _, _, label, place = description(dict(g))
            if g["historic_person"] and not ORG.search(label):
                continue
            if label and place:
                wanted.add((label,place))
        owners = owner_index(c,wanted,bmf_dir)
        reviewed = moved = proven = 0
        for item in _inputs(c):
            g = dict(item)
            if g["historic_person"]:
                _, _, label, place = description(g)
                if not ORG.search(label) or (label,place) not in owners:
                    continue
            # Do not infer an alignment from adjacent dollar amounts.
            neighbors = [valid_ein(z[0]) for z in c.execute("""SELECT recipient_ein FROM grants
                 WHERE filing_id=? AND id IN (?,?)""",(g["filing_id"],g["id"]-1,g["id"]+1))]
            result = assess(g, owners, previous=g["previous"] or "", neighbors=neighbors)
            if result is None or (g["historic_person"] and not result["chosen"]):
                continue
            row = result["row"]
            # A prior monthly acceptance that loses its owner proof becomes
            # unlinked, never inherited from the previous release by fallback.
            sig = effective_signature(row)
            old = g["prior_sig"] or effective_signature(g)
            amount = (g["cash_grant_amt"] or 0)+(g["non_cash_assistance_amt"] or 0)
            values=(g["id"],g["filing_id"],g["yr"],amount,"monthly",result["requested"],
                    result["applied"],0,result["previous"],result["chosen"],g["recipient_ein"],
                    row["recipient_ein"],result["reason"],result["hold"],old,sig,
                    *(row.get(k) for k in FIELDS))
            c.execute("INSERT OR REPLACE INTO grant_monthly_fields VALUES("+",".join("?"*len(values))+")",values)
            evidence = dict(filing=g["filing_id"],ordinal=g.get("filed_payee_ordinal"),
                            owners=result["evidence"],rule=RULESET)
            c.execute("INSERT OR REPLACE INTO grant_monthly_ledger VALUES(?,?,?,?,?,?,?)",
                      (g["id"],"monthly",result["previous"],result["chosen"],result["reason"],
                       json.dumps(evidence,sort_keys=True),result["applied"]))
            reviewed+=1
            moved+=bool(result["applied"])
            proven+=bool(result["chosen"])
        require(inputs==[stamp(previous),stamp(index)],"Inputs changed during field correction")
        reserve.check()
        total=c.execute("SELECT count(*) FROM grant_monthly_fields").fetchone()[0]
        require(total==c.execute("SELECT count(*) FROM grant_monthly_ledger").fetchone()[0],
                "Missing review history")
        c.commit()
        return dict(version=RULESET,controlled=total,checked=reviewed,changed_fields=moved,
                    distinct_sites=len(wanted),approved=proven,ai_enabled=False,verified=True)
