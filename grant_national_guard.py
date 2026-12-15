"""Safeguards for nationwide name-only inferences, shared by the resolver and payment release.

Only an unreviewed inference can be withheld. A competing EIN is evidence for
review, never authority to substitute a recipient or modify a donor filing.
"""
from collections import Counter, defaultdict
from datetime import date
import json
import re
import sqlite3

from grant_reported_ein import valid_ein
from release_bundle import require, utc

VERSION = "national-name-1"
NATIONAL = "name_unique_national_exact"
REVIEWED = "reviewed_unlink_name_only_payee_mismatch"


def _year(value):
    text = str(value or "")
    return int(text) if re.fullmatch(r"[0-9]{4}", text) and 1500 <= int(text) <= 9999 else None


def formation_year(history):
    """Require consistent formation answers with no earlier return in the index."""
    answers = set()
    earliest = None
    for tax_year, formed in history:
        year = _year(tax_year)
        if year:
            earliest = min(earliest or year, year)
        answer = _year(formed)
        if answer:
            answers.add(answer)
    if len(answers) == 1 and earliest and earliest >= min(answers):
        return min(answers)
    return None


def national_reason(*, name, state, assigned_state, proposed, reported, period_end,
                    formation, states, site_support=False, competing=False):
    """Return an abstention reason for an automatic national match, or an empty string."""
    try:
        end = date.fromisoformat(str(period_end)).year
    except ValueError:
        end = None
    if formation and end and end < formation:
        return "national_hold_before_formation"
    filed = valid_ein(reported)
    if filed:
        return "" if filed == proposed else "national_hold_different_filed_ein"
    if site_support:
        return ""
    if competing:
        return "national_hold_competing_site"
    state = (state or "").strip().upper()
    assigned_state = (assigned_state or "").strip().upper()
    if (state and assigned_state and state != assigned_state and state not in states
            and re.fullmatch("[A-Z]{2,5}", name or "")):
        return "national_hold_short_name"
    return ""


def _compatible(a, b):
    if not a or not b:
        return False
    if a.replace(" ", "") == b.replace(" ", ""):
        return True
    return min(len(a), len(b)) >= 3 and (f" {a} " in f" {b} " or f" {b} " in f" {a} ")


def _support(rows, name, donor, year, proposed):
    """Require independent donors, a single owner at the entire site and compatible names."""
    owners = set()
    witnesses = {}
    for yr, other, reported, label, gid in rows:
        if other == donor or abs(year - yr) > 2:
            continue
        owners.add(reported)
        if not _compatible(name, label):
            continue
        if reported == proposed:
            return True, {}
        if reported != donor:
            witnesses.setdefault(other, (reported, gid))
    if len(owners) == 1 and len(witnesses) >= 2:
        return False, dict(sorted(witnesses.items())[:2])
    return False, {}


def _candidates(db):
    # Materialize the small subset before fetching wider source rows. Never
    # update the table being iterated to find still-eligible payments.
    db.execute("""CREATE TEMP TABLE national_ids AS
        SELECT p.id,p.recipient_ein proposed FROM main.payment p NOT INDEXED
        WHERE p.method=? AND p.recipient_ein<>'' AND p.pending=0
        AND NOT EXISTS(SELECT 1 FROM main.effective e WHERE e.id=p.id)
        AND NOT EXISTS(SELECT 1 FROM main.ledger l WHERE l.id=p.id)""", (NATIONAL,))
    return db.execute("SELECT count(*) FROM national_ids").fetchone()[0]


def _history(db, site):
    history = defaultdict(list)
    for eid, yr, formation, state, a, b, city, postal in db.execute("""
        SELECT u.proposed,r.tax_year,f.formation_yr,r.state,r.us_address_line1,
               r.us_address_line2,r.city,r.zip
        FROM (SELECT DISTINCT proposed FROM national_ids) u
        CROSS JOIN src.returns r ON r.ein=u.proposed
        LEFT JOIN src.irs990_root f ON f.filing_id=r.filing_id"""):
        history[eid].append((yr, formation, (state or "").strip().upper(),
                             site(a, b, city, state, postal)))
    return {eid: (formation_year((y, f) for y, f, _, _ in rows),
                  {s for _, _, s, _ in rows}, {p for _, _, _, p in rows if p},
                  {(s, y) for y, _, s, _ in rows if y and s})
            for eid, rows in history.items()}


def _witnesses(db, site, normalize):
    """One sequential source pass for all candidate addresses, independent of past inferences."""
    from functools import lru_cache

    key = lru_cache(maxsize=200000)(site)
    wanted = {key(*r) for r in db.execute("""SELECT g.us_address_line1_txt,g.us_address_line2_txt,
                g.us_city_nm,g.us_state_abbreviation_cd,g.us_zip_cd
            FROM national_ids n CROSS JOIN src.grants g ON g.id=n.id""")}
    wanted.discard("")
    result = defaultdict(list)
    if not wanted:
        return result
    # Avoid joining every donor payment and copying its long name into Python.
    def at_site(*parts):
        return int(key(*parts) in wanted)

    db.create_function("national_site", 5, at_site, deterministic=True)
    try:
        for r in db.execute("""SELECT g.us_address_line1_txt,g.us_address_line2_txt,g.us_city_nm,
                   g.us_state_abbreviation_cd,g.us_zip_cd,p.yr,p.grantor_ein,g.recipient_ein,
                   g.business_name_line1_txt,g.business_name_line2_txt,p.id
            FROM src.grants g NOT INDEXED CROSS JOIN main.payment p
              ON p.id=g.id AND p.filing_id=g.filing_id
            WHERE g.recipient_ein IS NOT NULL AND length(g.recipient_ein)>=9
              AND g.us_zip_cd IS NOT NULL
              AND national_site(g.us_address_line1_txt,g.us_address_line2_txt,
                                g.us_city_nm,g.us_state_abbreviation_cd,g.us_zip_cd)"""):
            eid = valid_ein(r[7])
            if eid and eid != r[6]:
                result[key(*r[:5])].append((r[5], r[6], eid, normalize(" ".join(filter(None, r[8:10]))), r[10]))
    finally:
        db.create_function("national_site", 5, None)
    return result


def _unlink(db, r, label, reason, evidence):
    from grant_field_stage import FIELDS

    actor = "staging_review" if reason == REVIEWED else "national_guard"
    before = r["proposed"]
    # Preserve the raw input, including a conflicting supplied EIN. Only the
    # chosen recipient and confidence are cleared. No old AI answer can refill it.
    record = (r["id"], r["filing_id"], r["yr"], r["amount"], actor, 0, 0, 0,
              before, "", r["recipient_ein"], r["recipient_ein"], reason, 1, r["sig"], r["sig"],
              *(r.get(k) for k in FIELDS))
    db.execute("INSERT INTO main.effective VALUES(" + ",".join("?" * len(record)) + ")", record)
    db.execute("INSERT INTO main.ledger VALUES (?,?,?,?,?,?,?)",
               (r["id"], actor, before, "", reason, json.dumps(evidence, sort_keys=True), 0))
    changed = db.execute("""UPDATE main.payment
        SET recipient_ein='',recipient_name=?,method=?,confidence=NULL
        WHERE id=? AND recipient_ein=? AND method=? AND pending=0""",
        (label, reason, r["id"], before, NATIONAL))
    require(changed.rowcount == 1, "National candidate changed during review")


def apply(db, reserve, *, reviewed=()):
    """Screen a private staging projection with src attached read-only, before summary.

    Optional reviewed cases bind manual removals to a specific donor, amount,
    filing, payee, address and old assignment. Fail closed on stale instructions.
    Caller owns the transaction and reconciles the resulting linked totals.
    """
    from grant_evidence_keys import site
    from resolve_grant_recipients import normalize_name

    reserve.check()
    manual = {r["id"]: r for r in reviewed}
    require(len(manual) == len(reviewed), "Repeated manual unlink")
    reasons = Counter()
    removed = checked = 0
    count = _candidates(db)
    cursor = db.cursor()
    try:
        if count:
            print(utc(), "Checking recipient histories for", count, "national payments", flush=True)
            history = _history(db, site)
            reserve.check()
            print(utc(), "Checking independent donors at candidate addresses", flush=True)
            witnesses = _witnesses(db, site, normalize_name)
            reserve.check()
            print(utc(), "Reconciling national assignments", flush=True)
            cursor.row_factory = sqlite3.Row
            for row in cursor.execute("""SELECT g.*,p.yr,p.amount,p.sig,p.confidence,p.grantor_ein,
                       n.proposed,m.resolved_state,d.period_end
                FROM national_ids n CROSS JOIN main.payment p ON p.id=n.id
                CROSS JOIN src.grants g ON g.id=n.id AND g.filing_id=p.filing_id
                CROSS JOIN src.grant_recipient_resolved m ON m.grant_id=n.id
                CROSS JOIN src.returns d ON d.filing_id=p.filing_id
                WHERE m.resolved_ein=n.proposed AND m.match_method=?
                  AND g.filer_ein=p.grantor_ein AND d.ein=p.grantor_ein
                  AND coalesce(g.cash_grant_amt,0)+coalesce(g.non_cash_assistance_amt,0)=p.amount""",
                                      (NATIONAL,)):
                checked += 1
                if checked % 100000 == 0:
                    print(utc(), "Screened", checked, "of", count, "national payments", flush=True)
                r = dict(row)
                proposed, year = r["proposed"], r["yr"]
                formation, states, sites, by_year = history[proposed]
                label = " ".join(filter(None, (r["business_name_line1_txt"], r["business_name_line2_txt"])))
                name = normalize_name(label)
                state = (r["us_state_abbreviation_cd"] or "").strip().upper()
                place = site(r["us_address_line1_txt"], r["us_address_line2_txt"],
                             r["us_city_nm"], state, r["us_zip_cd"])
                local, alternative = _support(witnesses.get(place, ()), name, r["grantor_ein"], year, proposed)
                nearby = any((state, y) in by_year for y in range(year - 2, year + 3))
                reason = national_reason(name=name, state=state, assigned_state=r["resolved_state"],
                    proposed=proposed, reported=r["recipient_ein"], period_end=r["period_end"],
                    formation=formation, states=states, site_support=local or place in sites,
                    competing=bool(alternative) and not nearby)
                evidence = dict(rule=VERSION, original_method=NATIONAL, confidence=r["confidence"],
                    donor=r["grantor_ein"], filing=r["filing_id"], period_end=r["period_end"],
                    formation=formation, supplied=r["recipient_ein"], assigned_state=r["resolved_state"],
                    state=state, site=place, witnesses=alternative, screen=reason)
                if r["id"] in manual:
                    decision = manual.pop(r["id"])
                    identity = dict(id=r["id"], filing=r["filing_id"], grantor=r["grantor_ein"],
                                    amount=r["amount"], previous=proposed, label=label, site=place)
                    require(reason and not r["recipient_ein"] and decision == identity,
                            f"Review does not match source for payment {r['id']}")
                    evidence["review"] = decision
                    reason = REVIEWED
                if reason:
                    _unlink(db, r, label, reason, evidence)
                    reasons[reason] += 1
                    removed += r["amount"]
        require(checked == count, "National payment and original grant disagree")
        require(not manual, "Manual review is missing, held or already controlled")
        reserve.check()
        return dict(version=VERSION, examined=count, removed_links=sum(reasons.values()),
                    removed_dollars=removed, reasons=dict(reasons))
    finally:
        cursor.close()
        db.execute("DROP TABLE temp.national_ids")
