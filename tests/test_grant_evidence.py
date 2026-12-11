"""Small, synthetic staging run. No production inputs, model clients or network."""

import json
import sqlite3
from contextlib import closing

import pytest

import grant_evidence_cases as cases
import grant_evidence_corroboration as corroboration
import grant_evidence_disclosures as disclosures
import grant_evidence_followup as followup
import grant_evidence_keys as keys
import grant_evidence_match as match
import grant_evidence_search as search
import grant_evidence_verify as verify
import grant_evidence_xml as xml
import stage_grant_candidate_review as queue
import stage_grant_evidence as stage
from grant_review_evidence import RAW_FIELDS
from release_bundle import digest, ro

PAYEE = "301234567"
DONOR = "401234567"
OTHER = "501234567"
LABEL = "CASCADIA COMMUNITY HOSPITAL"


def profile(ein=PAYEE, year=2024, kind="return", name=LABEL):
    return match.Profile(ein, name, year, kind, str(year))


def vote(ein=PAYEE, donor=OTHER, year=2024, gid=7, canonical=1):
    return match.Witness(ein, year, donor, gid, canonical)


def test_conservative_identity_keys():
    assert keys.name_key("The Cascadia Cmnty Hosp., Inc.") == LABEL
    assert keys.name_key("Cascadia Hospital Foundation") != LABEL
    assert keys.relationship("CASCADIA COMMUNITY HOSPIT", LABEL) == "truncated"
    assert keys.relationship(LABEL, LABEL + " FOUNDATION") == "different_role"
    assert keys.relationship("CASCADIA UNIV", "CASCADIA UNIVERSITY FOUNDATION") not in match.SUPPORT
    assert keys.relationship("CASCADIA CO", "CASCADIA COUNTY") == "abbreviation"
    assert keys.street_key("100 Seventh Street NE", "Suite 7") == keys.street_key(
        "100 7TH ST NE 7", None
    )
    assert keys.street_key("3 Main St", None) != keys.street_key("3 Main St", "#8")
    assert not keys.street_key("c/o Cascadia", "3 Main St")
    assert keys.street_key("P.O. Box 14", None) == "PO BOX 14"
    assert not keys.valid_ein("123456789")
    assert keys.valid_ein("30-1234567") == PAYEE
    assert not keys.location("Portland", "OR", "00000")


def test_independence_ambiguity_and_aged_claims():
    def decision(legal, witnesses, **kw):
        return match.assess(LABEL, DONOR, 2024, legal, witnesses, **kw)

    assert decision([profile()], [vote()]).ein == PAYEE
    assert decision([profile()], [vote(donor=DONOR)]).ein == ""
    assert decision([profile()], [vote(canonical=0)]).ein == ""
    assert decision([profile()], [vote(year=2022)]).ein == ""
    assert decision([profile()], [vote()], withheld={OTHER}).ein == ""
    assert decision([profile(), profile(year=2023)], []).reason == "two_dated_returns"
    assert not decision([profile(), profile()], []).ein
    assert not decision([profile(), profile(ein=OTHER)], [vote()]).ein
    assert decision([profile(DONOR)], [vote()]).reason == "self_candidate"
    assert (
        decision([profile()], [vote(), vote(ein="609876543", canonical=0)]).reason
        == "conflicting_donors"
    )
    assert decision([profile(kind="bmf_sort_name")], []).reason == "alias_only"
    bmf = [profile(year=None, kind="bmf_name")]
    assert not decision(bmf, [vote(), vote(gid=11)]).ein
    assert decision(bmf, [vote(), vote(donor="609876543", gid=11)]).reason == "two_donors_and_register"
    assert not decision([profile()] * (match.MAX_BLOCK + 1), [vote()]).ein
    assert verify.related_label(LABEL, LABEL + " FOUNDATION")
    assert verify.related_label("RIVER VIEW UNIVERSITY", "RIVERVIEW UNIVERSITY ALUMNI")
    assert not verify.related_label(LABEL, "WILLOW SPORTS CLUB")


def test_offices_and_suites_require_independent_donors():
    place = "OR97301|SALEM|10 OAK ST"
    assert followup.address_change(place, place + " STE 4") == "unit_omitted"
    assert not followup.address_change(place + " STE 9", place + " STE 4")
    assert not followup.address_change(place, place.replace("97301", "97302"))
    assert not followup.separate_offices(place + " STE 1", place + " STE 2")
    assert followup.separate_offices(place, place.replace("10 OAK", "22 ELM"))
    voters = [vote(), vote(year=2023, gid=8)]
    assert not followup.votes(voters, DONOR, 2024)[0]
    voters.append(vote(donor="601234567", year=2023, gid=9))
    assert followup.votes(voters, DONOR, 2024) == (PAYEE, (7, 9))
    assert not followup.votes(voters, DONOR, 2024, {OTHER})[0]
    assert not followup.votes(voters, DONOR, 2022)[0]


def test_self_disclosures_are_flags_not_recipient_names():
    assert disclosures.category("284 nonprofit agencies receiving aid") == "multiple_recipients"
    assert (
        disclosures.category("Under the Health Insurance Portability and Account") == "privacy_notice"
    )
    assert disclosures.category("SEE GRANT LISTING ATTACHED") == "schedule_reference"
    assert (
        disclosures.category("Hill Foundation 2024 Grants", "Hill Foundation Inc")
        == "annual_grant_list"
    )
    assert not disclosures.category("Hill Foundation 2024 Grants", "A Different Foundation")
    assert not disclosures.category("Grants Pass Community Foundation")
    assert not disclosures.category("Health Insurance Association of Oregon")


def test_second_office_requires_two_years_and_distinct_donors():
    place = "OR97301|SALEM|2 OAK ST"
    target = dict(
        id=10,
        donor=DONOR,
        yr=2024,
        street="2 Oak St",
        line2="",
        city="Salem",
        state="OR",
        zip="97301",
        label=LABEL,
        key_name=LABEL,
        place=place,
    )
    reports = [
        dict(target, id=i, donor=str(500000000 + i), reported=PAYEE, yr=yr)
        for i, yr in [(1, 2024), (2, 2024), (3, 2023)]
    ]
    payments = [
        (p, dict(ein=p["donor"], year=p["yr"], payments={str(p["id"]): [1, "abc"]}))
        for p in [target, *reports]
    ]
    v = match.Outcome("second_office", PAYEE, ("f1", "f2"), (1, 2, 3), (), "separate_streets")
    receipts = [
        dict(legal=LABEL, place="OR97301|SALEM|100 MAPLE RD", year=year, ein=PAYEE)
        for year in (2024, 2023)
    ]
    assert xml.confirm(target, v, receipts, payments, []) == ""
    assert xml.confirm(target, v, receipts[:1], payments, []) == "missing_recipient_return"
    receipts[1]["year"] = 2024
    assert xml.confirm(target, v, receipts, payments, []) == "second_office_unconfirmed"
    receipts[1]["year"] = 2023
    receipts[1]["place"] = "OR97301|SALEM|2 OAK ST STE 77"
    assert xml.confirm(target, v, receipts, payments, []) == "second_office_unconfirmed"


def test_conflict_windows_are_review_only(tmp_path):
    from grant_evidence_index import SCHEMA, register

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(stage.SCHEMA + SCHEMA)
        register(db)
        stage.advance(db, "payments", 4, True, 0)
        for i, year in enumerate((2023, 2020, 2017, 2024), 1):
            db.execute(
                """INSERT INTO payment(id,filing,donor,yr,label,street,city,state,zip,
                reported,live,source,status,method,live_name) VALUES(?,'giver',?,?,'Cascadia Hospital',
                '1 Hill St','Salem','OR','97301',?,?,'deterministic',?,'address_unique','Cascadia Foundation')""",
                (
                    i,
                    DONOR,
                    year,
                    PAYEE if i == 4 else "",
                    PAYEE,
                    "ein_exact" if i == 4 else "address_unique",
                ),
            )
        db.execute(
            """INSERT INTO witness VALUES(10,'OR97301|SALEM|1 HILL ST','CASCADIA HOSPITAL',
                   ?,2024,'601234567',1)""",
            (OTHER,),
        )
        followup.disagreements(db, tmp_path, 0)
        assert dict(db.execute("SELECT id,reason FROM risk")) == {
            1: "contrary_donor_ein",
            2: "historical_donor_ein",
            4: "reported_identity_conflict",
        }
        assert db.execute("SELECT count(*) FROM payment WHERE live=?", (PAYEE,)).fetchone() == (4,)


def test_corroboration_excludes_original_and_already_counted_donors():
    from grant_evidence_index import SCHEMA

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(stage.SCHEMA + SCHEMA)
        db.executescript("""
            ATTACH ':memory:' AS source;
            CREATE TABLE source.canonical_by_ein_year(ein,filing_id,tax_year);
            CREATE TABLE source.returns(filing_id,ein,org_name,us_address_line1,us_address_line2,city,state,zip);
            CREATE TABLE source.grant_filer_name_source(filing_id,ein,legal_name);
        """)
        target = dict(
            id=1,
            street="1 Sea Rd",
            line2="",
            city="Salem",
            state="OR",
            zip="97301",
            label=LABEL,
            donor=DONOR,
            yr=2024,
            amount=125,
        )
        for gid, donor in enumerate([DONOR, OTHER, OTHER, "601234567", PAYEE], 1):
            db.execute("INSERT INTO payment(id,donor,filing) VALUES(?,?,?)", (gid, donor, str(gid)))
            db.execute(
                "INSERT INTO witness VALUES(?,'OR97301|SALEM|1 SEA RD',?,?,2024,?,1)",
                (gid, LABEL, PAYEE, donor),
            )
        row = corroboration.extra_sources(db, target, PAYEE, {1, 2}, {"1", "2"})
        assert row["donor"]["id"] == 4 and row["legal"] is None
        db.execute("UPDATE witness SET canonical=0 WHERE id=4")
        assert corroboration.extra_sources(db, target, PAYEE, {1, 2}, {"1", "2"})["donor"] is None


def test_candidates_retain_original_owner_and_rank():
    details = [dict(ein=str(i), relationship="different_role") for i in range(21)]
    details[1]["relationship"] = details[20]["relationship"] = "exact"
    order = search.name_first(details, {"8": "chartered_name"})
    assert order[:3] == ["1", "8", "0"] and order[-1] == "20"
    assert [row["ein"] for row in details] == [str(i) for i in range(21)]
    assert set(order) == {row["ein"] for row in details}
    rows = [dict(ein="351234567", source="bmf_sort_name", name_score=1, zip_match=1, exact_address=1)]
    assert search.trigger(rows) == "aliases"
    assert search.trigger([]) == "empty"
    assert search.trigger([{**rows[0], "source": "bmf_name"}]) == ""
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE org_identity(ein,name_norm,state,source,identity_key)")
        db.execute(
            "INSERT INTO org_identity VALUES(?,?,?,?,?)",
            (PAYEE, "TRUSTEES OF THE CASCADIA UNIVERSITY", "OR", "bmf_name", "1"),
        )
        sig = {"recipient_name_norm": "CASCADIA UNIVERSITY", "state": "OR", "zip5": ""}
        packet = search.extend(db, sig, rows, [PAYEE, OTHER])
        assert packet["original"] == ["351234567"]
        assert packet["added"] == {PAYEE: "chartered_name", OTHER: "other_filing_or_postcode"}
        assert len(rows) == 1


def filing(path, ein, name, year, body="", street="1 Sea Rd"):
    path.write_text(
        f"""<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>{year}</TaxYr>
     <Filer><EIN>{ein}</EIN><BusinessName><BusinessNameLine1Txt>{name}</BusinessNameLine1Txt>
     </BusinessName><USAddress><AddressLine1Txt>{street}</AddressLine1Txt><CityNm>Salem</CityNm>
     <StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>97301</ZIPCd></USAddress></Filer>
     </ReturnHeader><ReturnData><IRS990/><IRS990ScheduleI>{body}</IRS990ScheduleI></ReturnData></Return>""",
        encoding="utf-8",
    )
    return xml.loader.extract_file(str(path))


def fixture(root):
    source = root / "main.sqlite"
    work = root / "work.sqlite"
    folder = root / "xml"
    folder.mkdir()
    group = f"""<RecipientTable><RecipientBusinessName><BusinessNameLine1Txt>{LABEL}</BusinessNameLine1Txt>
      </RecipientBusinessName><RecipientUSAddress><AddressLine1Txt>1 Sea Road</AddressLine1Txt>
      <CityNm>Salem</CityNm><StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>97301</ZIPCd>
      </RecipientUSAddress><CashGrantAmt>125</CashGrantAmt></RecipientTable>"""
    rows = filing(
        folder / "giver.xml",
        DONOR,
        "Local Grantmaker",
        2024,
        "<RecipientTable/>" + group * 2,
        "9 Oak Rd",
    )["grants"]
    assert len(rows) == 2
    with closing(sqlite3.connect(source)) as db:
        db.executescript("""
        CREATE TABLE returns(filing_id TEXT PRIMARY KEY,ein,org_name,dba_name,us_address_line1,
               us_address_line2,city,state,zip,source_file,tax_year);
        CREATE TABLE canonical_by_ein_year(filing_id,ein,tax_year);
        CREATE TABLE grant_filer_name_source(filing_id,ein,legal_name);
        CREATE TABLE grant_recipient_filed_review_history(grant_id);
        CREATE TABLE grant_recipient_ai_decision(signature_hash);
        CREATE TABLE grant_recipient_ai_applied(grant_id);
        CREATE TABLE grant_recipient_nonspecific_label(label,donor_name);
        CREATE TABLE grant_recipient_resolved(grant_id,recipient_reported_name,grantor_name,resolved_ein);
        CREATE TABLE grant_recipient_resolved_plus_ai_v1(grant_id,filing_id,grantor_ein,tax_year,total_amount,
         final_resolved_ein,final_match_source,match_status,match_method,warning_flags,
         recipient_reported_name,final_resolved_org_name);
        INSERT INTO grant_recipient_ai_decision VALUES('previously-reviewed');
        """)
        for table in cases.HOLD_TABLES:
            db.execute(f"CREATE TABLE {table}(signature_hash)")
        db.execute(
            f"CREATE TABLE grants(id INTEGER PRIMARY KEY,{','.join(RAW_FIELDS)},filed_payee_source,recipient_person_nm)"
        )
        for fid, ein, name, yr, street in [
            ("giver", DONOR, "Local Grantmaker", 2024, "9 Oak Rd"),
            ("recipient", PAYEE, LABEL, 2024, "1 Sea Rd"),
            ("previous", PAYEE, LABEL, 2023, "1 Sea Rd"),
        ]:
            file = folder / (fid + ".xml")
            if fid != "giver":
                filing(file, ein, name, yr)
            db.execute(
                "INSERT INTO returns VALUES(?,?,?,NULL,?,NULL,'Salem','OR','97301',?,?)",
                (fid, ein, name, street, str(file), yr),
            )
            db.execute("INSERT INTO canonical_by_ein_year VALUES(?,?,?)", (fid, ein, yr))
        for gid, row in enumerate(rows, 1):
            db.execute(
                f"INSERT INTO grants VALUES(?,{','.join('?' for _ in RAW_FIELDS)},NULL,NULL)",
                [gid] + [row.get(k) for k in RAW_FIELDS],
            )
            db.execute(
                "INSERT INTO grant_recipient_resolved VALUES(?,?,'Local Grantmaker','')", (gid, LABEL)
            )
            db.execute(
                """INSERT INTO grant_recipient_resolved_plus_ai_v1 VALUES(?,'giver',?,2024,125,'',
                   'deterministic','unresolved','none','',?,'')""",
                (gid, DONOR, LABEL),
            )
        db.commit()
    with closing(sqlite3.connect(work)) as db:
        db.executescript("""
        CREATE TABLE org_identity(identity_id INTEGER PRIMARY KEY,identity_key,ein,display_name,legal_name,
          source,name_norm,street,city,state,zip5,status,tax_year,filing_id);
        CREATE TABLE grant_recipient_signature_grant(grant_id,signature_hash);
        INSERT INTO grant_recipient_signature_grant VALUES(1,'open'),(2,'previously-reviewed');
        CREATE TABLE grant_recipient_signature(signature_hash,reported_ein,recipient_name,recipient_name_norm,
             zip5,state,total_amount);
        INSERT INTO grant_recipient_signature VALUES('open','','Example','EXAMPLE','','OR',125);
        CREATE TABLE grant_recipient_ai_candidate(signature_hash,candidate_rank,source,ein);
        """)
    return source, work, folder


def test_end_to_end_read_only_and_revalidate(tmp_path):
    source, work, folder = fixture(tmp_path)
    out = tmp_path / "run"
    before = [digest(p) for p in (source, work)]
    args = [
        "--db",
        str(source),
        "--work-db",
        str(work),
        "--run-dir",
        str(out),
        "--min-free-gib",
        "0",
        "--step",
        "verify",
        "--workers",
        "1",
        "--xml-root",
        str(folder),
        "--bmf-dir",
        str(tmp_path),
    ]
    stage.main(args)
    extra = json.loads((out / "corroboration.json").read_text())
    assert extra["totals"] == {"original_checks_only": {"grants": 1, "dollars": 125}}
    stage.main(["corroborate" if arg == "verify" else arg for arg in args])
    assert extra["items"] == json.loads((out / "corroboration.json").read_text())["items"]
    with closing(ro(out / "evidence.sqlite")) as db:
        rows = db.execute("SELECT grant_id,recipient_ein,evidence FROM staged_grant_links").fetchall()
        plan = db.execute("EXPLAIN QUERY PLAN SELECT sum(amount) FROM staged_grant_links")
        assert all("SCAN p" not in row[3] for row in plan)
        assert len(rows) == 1 and rows[0][:2] == (1, PAYEE)
        assert json.loads(rows[0][2])["grants"][0]["ordinal_and_raw_hash"][0] == 2
        assert db.execute("SELECT reason FROM assessment WHERE id=2").fetchone() == ("prior_decision",)
    review = tmp_path / "review"
    qargs = [
        "--work-db",
        str(work),
        "--run-dir",
        str(out),
        "--review-dir",
        str(review),
        "--signature",
        "open",
        "--min-free-gib",
        "0",
    ]
    queue.main(qargs)
    queue.main(qargs)
    assert json.loads((review / "review.json").read_text())["new_packets"] == 0
    with pytest.raises(ValueError, match="Candidate inputs changed"):
        queue.main(
            [
                "--work-db",
                str(work),
                "--run-dir",
                str(out),
                "--review-dir",
                str(review),
                "--min-free-gib",
                "0",
            ]
        )
    second = tmp_path / "parallel"
    queue.main([str(second) if arg == str(review) else arg for arg in qargs] + ["--workers", "2"])
    with closing(ro(review / "candidates.sqlite")) as a, closing(ro(second / "candidates.sqlite")) as b:
        assert (
            a.execute("SELECT * FROM packets").fetchall()
            == b.execute("SELECT * FROM packets").fetchall()
        )
    # Only one requested payment, two matching source rows, one remaining XML occurrence.
    donor = folder / "giver.xml"
    text = donor.read_text()
    donor.write_text(text.replace("125", "225", 1))
    stage.main(args)
    with closing(ro(out / "evidence.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM staged_grant_links").fetchone() == (0,)
        assert db.execute("SELECT reason FROM checks WHERE id=1").fetchone() == (
            "payment_xml_missing_or_changed",
        )
    assert before == [digest(p) for p in (source, work)]
    with closing(sqlite3.connect(work)) as db:
        db.execute("CREATE TABLE changed(x)")
    with pytest.raises(ValueError, match="Input release changed"):
        stage.main(args)


def test_does_not_write_sources_or_run_below_reserve(tmp_path):
    source, work, folder = fixture(tmp_path)
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        stage.attach_readonly(db, "source", source)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM source.grants")
    with pytest.raises(ValueError, match="reserve"):
        stage.space(tmp_path, 10**9)
    with pytest.raises(ValueError, match="overlaps"):
        stage.protect_outputs(tmp_path, [source.rename(tmp_path / "evidence.sqlite")])
