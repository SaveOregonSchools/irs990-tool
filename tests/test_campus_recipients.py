import json
import sqlite3
from contextlib import closing
from xml.etree import ElementTree

import pytest

import grant_ai_assist_v1 as ai
import grant_campus_recipients as campus
import grant_recipient_source_reviews as reviews
import grant_review_evidence as evidence
import rebuild_irs990_slim_clean as loader

SCHOOL = "846000558"
CHAPTER = "333771691"
RIVAL = "840613140"


def fixture(folder, *, target_tax="PUBLIC UNIVERSITY", rival_tax="", private=False):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("ATTACH ':memory:' AS grant_work")
    conn.executescript(f"""
        CREATE TABLE returns(filing_id TEXT PRIMARY KEY,ein,org_name,source_file);
        CREATE TABLE canonical_by_ein_year(filing_id TEXT PRIMARY KEY);
        CREATE TABLE grants(id INTEGER PRIMARY KEY,{",".join(evidence.RAW_FIELDS)});
        CREATE TABLE {ai.RESOLVED_TABLE}(grant_id INTEGER PRIMARY KEY,filing_id,grantor_ein,grantor_name,
            recipient_reported_name,recipient_reported_ein,resolved_ein,resolved_org_name,match_status,confidence);
        CREATE TABLE {ai.APPLIED_TABLE}(grant_id INTEGER PRIMARY KEY,signature_hash,selected_ein,selected_name,model,ai_confidence,ai_decision);
        CREATE TABLE grant_work.org_identity(ein,legal_name,source,subsection);
    """)
    conn.execute(
        "INSERT INTO grant_work.org_identity VALUES (?,?,?,?)",
        (CHAPTER, "DELTA UPSILON INTERNATIONAL FRATERNITY", "bmf_name", "07"),
    )
    if private:
        conn.execute(
            "INSERT INTO grant_work.org_identity VALUES (?,?,?,?)",
            (SCHOOL, "TRUSTEES OF EXAMPLE UNIVERSITY", "bmf_name", "03"),
        )
    for gid, reported, tax, name in [
        (1, "", target_tax, "Example University"),
        (2, SCHOOL, "GOV", "Example University"),
        (3, SCHOOL, "GOVERNMENT", "EXAMPLE UNIVERSITY"),
        (4, RIVAL, rival_tax, "Example University"),
        (5, CHAPTER, "501(c)(7)", "Example University"),
        (6, "", "", "Example University Delta Upsilon Chapter"),
    ]:
        donor = f"93123456{gid}"
        fid = f"filing{gid}"
        path = folder / (fid + ".xml")
        xml = f"""<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2023</TaxYr>
            <Filer><EIN>{donor}</EIN><BusinessName><BusinessNameLine1Txt>Donor {gid}</BusinessNameLine1Txt></BusinessName></Filer>
            </ReturnHeader><ReturnData><IRS990/><IRS990ScheduleI><RecipientTable>
            <RecipientEIN>{reported}</RecipientEIN><RecipientBusinessName><BusinessNameLine1Txt>{name}</BusinessNameLine1Txt></RecipientBusinessName>
            <USAddress><AddressLine1Txt>1 Campus Way</AddressLine1Txt><CityNm>Gun City</CityNm><StateAbbreviationCd>CO</StateAbbreviationCd><ZIPCd>81231</ZIPCd></USAddress>
            <IRCSectionDesc>{tax}</IRCSectionDesc><CashGrantAmt>{gid * 125}</CashGrantAmt><PurposeOfGrantTxt>Education</PurposeOfGrantTxt>
            </RecipientTable></IRS990ScheduleI></ReturnData></Return>"""
        path.write_text(xml, encoding="utf8")
        root = ElementTree.fromstring(xml)
        header = loader.header_extract(root, path)
        raw = loader.extract_paid_grants(loader.find_groups(root, loader.GROUP_TAGS["grants"]), header)[0]
        conn.execute("INSERT INTO returns VALUES (?,?,?,?)", (fid, donor, header["org_name"], str(path)))
        conn.execute("INSERT INTO canonical_by_ein_year VALUES (?)", (fid,))
        conn.execute(
            "INSERT INTO grants VALUES (" + ",".join("?" for _ in range(len(evidence.RAW_FIELDS) + 1)) + ")",
            [gid, *[raw[k] for k in evidence.RAW_FIELDS]],
        )
        conn.execute(
            f"INSERT INTO {ai.RESOLVED_TABLE} VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                gid,
                fid,
                donor,
                header["org_name"],
                name,
                reported,
                CHAPTER if gid in (5, 6) else "",
                "",
                "unresolved",
                0,
            ),
        )
        if gid == 1:
            conn.execute(
                f"INSERT INTO {ai.APPLIED_TABLE} VALUES (?,?,?,?,?,?,?)",
                (
                    gid,
                    "old-rule",
                    CHAPTER,
                    "Example University Chapter",
                    "rule:candidate_evidence",
                    0.92,
                    "SELECT_CANDIDATE",
                ),
            )
    ai._create_final_view(conn)
    return conn


def test_independent_government_payments_and_unchanged_originals_survive_replay(tmp_path):
    with closing(fixture(tmp_path)) as conn:
        prior = [tuple(r) for r in conn.execute(f"SELECT * FROM {ai.APPLIED_TABLE}")]
        assert campus.refresh(conn) == 1
        ai.refresh_final_view(conn)
        source, who = conn.execute(
            f"SELECT final_match_source,final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=1"
        ).fetchone()
        assert (source, who) == (reviews.CONFIRMED, SCHOOL)
        assert {r[0] for r in conn.execute(f"SELECT grant_id FROM {reviews.TABLE}")} == {1}
        assert [tuple(r) for r in conn.execute(f"SELECT * FROM {ai.APPLIED_TABLE}")] == prior
        reviews.verify_materialized(conn)
        row = conn.execute(f"SELECT record_json FROM {reviews.TABLE}").fetchone()
        record = json.loads(row[0])
        assert {w["donor_ein"] for w in record["witnesses"]} == {"931234562", "931234563"}
        assert RIVAL in record["compared_eins"]
        assert campus.refresh(conn) == 0
        with pytest.raises(ValueError, match="Generate campus"):
            reviews.install(conn, [record], tmp_path)
        conn.execute("DELETE FROM canonical_by_ein_year WHERE filing_id='filing3'")
        assert campus.refresh(conn) == 1
        assert tuple(
            conn.execute(
                f"SELECT final_match_source,final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=1"
            ).fetchone()
        ) == (reviews.UNRESOLVED, "")
        assert conn.execute(f"SELECT count(*) FROM {reviews.HISTORY}").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("target_tax", "rival_tax", "private"),
    [("PUBLIC UNIVERSITY", "GOV", False), ("", "", True), ("PUBLIC UNIVERSITY", "GOV", True)],
)
def test_conflicting_government_witness_or_private_singleton_remains_open(
    tmp_path, target_tax, rival_tax, private
):
    with closing(fixture(tmp_path, target_tax=target_tax, rival_tax=rival_tax, private=private)) as conn:
        rows, _ = campus.compile_records(conn)
        assert rows[1][0]["selected_ein"] == ""
        assert all(r[0]["grant_id"] not in (5, 6) for r in rows.values())


def test_raw_xml_mismatch_and_an_explicitly_excluded_recipient(tmp_path):
    with closing(fixture(tmp_path)) as conn:
        rows, _ = campus.compile_records(conn)
        evidence.create_table(conn, evidence.EXCLUSIONS)
        conn.execute(
            f"INSERT INTO {evidence.EXCLUSIONS} VALUES (?,?,?,?)",
            (rows[1][0]["signature_hash"], SCHOOL, "Prior filed contradiction", "{}"),
        )
        assert campus.compile_records(conn)[0][1][0]["disposition"] == "unresolved"
        path = tmp_path / "filing1.xml"
        path.write_text(path.read_text().replace(">125<", ">128<"))
        with pytest.raises(ValueError, match="Paid grant differs"):
            campus.compile_records(conn)


def test_missing_original_holds_only_its_payment_and_recovers_after_it_returns(tmp_path):
    with closing(fixture(tmp_path)) as conn:
        path = tmp_path / "filing1.xml"
        original = path.read_bytes()
        path.unlink()
        assert campus.refresh(conn) == 1
        ai.refresh_final_view(conn)
        assert tuple(
            conn.execute(
                f"SELECT final_match_source,final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=1"
            ).fetchone()
        ) == (reviews.PENDING, "")
        path.write_bytes(original)
        assert campus.refresh(conn) == 1
        assert tuple(
            conn.execute(
                f"SELECT final_match_source,final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=1"
            ).fetchone()
        ) == (reviews.CONFIRMED, SCHOOL)


def test_right_ordinal_when_only_the_second_identical_payment_is_requested(tmp_path):
    from copy import deepcopy
    from grant_campus_sources import read_sources

    with closing(fixture(tmp_path)) as conn:
        path = tmp_path / "filing1.xml"
        root = ElementTree.parse(path)
        schedule = root.find(".//IRS990ScheduleI")
        second = deepcopy(schedule.find("RecipientTable"))
        ElementTree.SubElement(second, "RecipientFoundationStatusTxt").text = "SECOND ENTRY"
        schedule.append(second)
        root.write(path, encoding="utf-8")
        values = conn.execute("SELECT * FROM grants WHERE id=1").fetchone()
        conn.execute(f"INSERT INTO grants VALUES ({','.join('?' for _ in values)})", [7, *values[1:]])
        conn.execute("UPDATE returns SET source_file='Z:/retired/XML/filing1.xml' WHERE filing_id='filing1'")
        requests = {7: ("filing1", evidence.raw_digest(values))}
        found = read_sources(conn, requests, xml_root=tmp_path)
        assert found[7]["ordinal"] == 2 and "SECOND ENTRY" in found[7]["tax_fields"]
        conn.execute("DELETE FROM grants WHERE id=1")
        assert read_sources(conn, requests, xml_root=tmp_path) == {}
