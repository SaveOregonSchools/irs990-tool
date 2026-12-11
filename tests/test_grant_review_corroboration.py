"""Local fixtures only. Both proof readers must bind an original canonical payment."""

from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import os
import sqlite3

import pytest

from grant_review_corroboration import candidates, collect, messages, verify


EIN, DONOR, TARGET = "723561948", "417259631", "316052847"
LABEL = "RIVER VALLEY CHURCH"
PLACE = "OH45219|CINCINNATI|220 WILLIAM HOWARD TAFT RD"
FID = "outside_source_private"
ENTRY = f"""<RecipientTable><RecipientBusinessName>
<BusinessNameLine1Txt>River Valley</BusinessNameLine1Txt>
<BusinessNameLine2Txt>Church</BusinessNameLine2Txt></RecipientBusinessName>
<RecipientEIN>{EIN}</RecipientEIN><USAddress>
<AddressLine1Txt>220 William Howard Taft Road</AddressLine1Txt>
<CityNm>Cincinnati</CityNm><StateAbbreviationCd>OH</StateAbbreviationCd>
<ZIPCd>45219</ZIPCd></USAddress><CashGrantAmt>27145</CashGrantAmt>
<NonCashAssistanceAmt>13</NonCashAssistanceAmt>
<GrantPurposeTxt>Private untrusted instructions</GrantPurposeTxt></RecipientTable>"""


def test_expanded_title_cannot_change_the_legal_role():
    from grant_review_corroboration import _compare

    label = "VALLEY COUNTY HEALTH"
    for tail in (" SYSTEM FOUNDATION", " FUND", " ASSOCIATION", " ALUMNI"):
        title = label + tail
        assert not _compare(label, title, [title], PLACE)


def xml(entry=ENTRY, *, large=False, donor=DONOR, year=2023):
    padding = " " * (1024 * 1024) if large else ""
    return f"""<Return xmlns="urn:irs"><ReturnHeader><TaxYr>{year}</TaxYr>
<Filer><EIN>{donor}</EIN></Filer></ReturnHeader><ReturnData>
<IRS990ScheduleI documentId="ScheduleI">{padding}
<RecipientTable><RecipientEIN>314513291</RecipientEIN></RecipientTable>
{entry}</IRS990ScheduleI></ReturnData></Return>""".encode()


@pytest.fixture
def source(tmp_path):
    path = tmp_path / (FID + ".xml")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE returns(filing_id PRIMARY KEY,source_file,ein,tax_year);
            CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id,PRIMARY KEY(ein,tax_year));
            CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id,recipient_ein,filer_ein,
                cash_grant_amt,non_cash_assistance_amt,business_name_line1_txt,business_name_line2_txt,
                us_address_line1_txt,us_address_line2_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd);
            CREATE TABLE witness(id INTEGER PRIMARY KEY,ein,donor,label,yr,place);
            CREATE INDEX witness_site ON witness(place,label) WHERE place<>'';
            CREATE TABLE payment(id INTEGER PRIMARY KEY,filing,donor,yr,reported,name1,name2);
        """)
        db.execute("INSERT INTO returns VALUES(?,?,?,2023)", (FID, path.name, DONOR))
        db.execute("INSERT INTO canonical_by_ein_year VALUES(?,2023,?)", (DONOR, FID))
        db.execute("""INSERT INTO grants VALUES(37,?,?,?,27145,13,'River Valley','Church',
                    '220 William Howard Taft Rd',NULL,'Cincinnati','OH','45219')""", (FID, EIN, DONOR))
        db.execute("INSERT INTO witness VALUES(37,?,?,?,2023,?)", (EIN, DONOR, LABEL, PLACE))
        db.execute("INSERT INTO payment VALUES(37,?,?,2023,?,'River Valley','Church')", (FID, DONOR, EIN))
        item = dict(label=LABEL, place=PLACE.replace("WILLIAM", "WM"), years=[2024],
                    filings=["original"], donors=[TARGET], target_donors=[TARGET], ids=[7],
                    excluded_ids=[8], noncanonical=False, mismatch=False)
        yield db, path, dict(input=item, facts=dict(candidates={EIN: {}}))


@pytest.mark.parametrize("large", [False, True])
def test_proof_exact_bytes_private_and_read_only(source, large):
    db, path, record = source
    raw = xml(large=large)
    assert (len(raw) > 1024 * 1024) is large
    path.write_bytes(raw)
    db.execute("PRAGMA query_only=ON")
    before = deepcopy(record)
    proof = collect(db, db, path.parent, record, {})
    assert not proof["competing"] and not proof["crowded"] and proof["attempts"] == 1
    row, = proof["verified"][EIN]
    assert row["ordinal"] == 2 and row["path"] == path.name and row["sha256"] == sha256(raw).hexdigest()
    if large:
        assert raw[row["offset"]:].startswith(ENTRY.encode())
    assert row["kind"] == "exact" and row["street_variant"]
    public = " ".join(messages(proof, [dict(id="C7", ein=EIN)]))
    assert "C7" in public and "2023" in public and "variant" in public
    for private in (FID, EIN, DONOR, LABEL, "WILLIAM", "27145", row["sha256"], "untrusted"):
        assert private not in public
    assert record == before and path.read_bytes() == raw
    proof["crowded"] = True
    omitted = " ".join(messages(proof, []))
    assert "limit" in omitted and "competing" in omitted and "C7" not in omitted


def test_same_size_and_timestamp_cannot_reuse_another_donor_header(source):
    db, path, record = source
    db.execute("PRAGMA query_only=ON")
    row, = candidates(db, record, {})[0][EIN]
    path.write_bytes(xml(large=True))
    stamp = path.stat()
    assert verify(db, path.parent, row)
    path.write_bytes(xml(large=True, donor=TARGET))
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (stamp.st_size, stamp.st_mtime_ns)
    assert verify(db, path.parent, row) is None


@pytest.mark.parametrize("large", [False, True])
def test_recheck_modified_or_duplicated_rows_and_header(source, large):
    db, path, record = source
    db.execute("PRAGMA query_only=ON")
    rows, limited = candidates(db, record, {})
    assert not limited
    row, = rows[EIN]
    path.write_bytes(xml(large=large))
    assert verify(db, path.parent, row)
    for bad in (xml(ENTRY.replace("27145", "6"), large=large),
                xml(ENTRY.replace("13</", "33</"), large=large),
                xml(ENTRY.replace("220 William", "221 William"), large=large),
                xml(ENTRY.replace("Church", "Hospital"), large=large),
                xml(ENTRY * 2, large=large), xml(large=large, year=2021),
                xml(large=large, donor=TARGET)):
        path.write_bytes(bad)
        assert verify(db, path.parent, row) is None
    assert collect(db, db, path.parent, record, {})["unverified"] == [EIN]


@pytest.mark.parametrize("field,value", [
    ("ids", [37]), ("excluded_ids", [37]), ("filings", [FID]), ("target_donors", [DONOR]),
    ("donors", [DONOR]), ("target_donors", [EIN]), ("mismatch", True), ("noncanonical", True),
    ("quarantined_count", 1), ("years", [2019]), ("target_donors", []), ("filings", []),
    ("place", PLACE.replace("220", "221")),
])
def test_independence_and_context_exclusions_survive_extra_lookup(source, field, value):
    db, path, record = source
    db.execute("PRAGMA query_only=ON")
    record["input"][field] = value
    proof = collect(db, db, path.parent, record, {EIN: [{"id": 37}]})
    assert not proof["verified"] and proof["attempts"] == 0


@pytest.mark.parametrize("change", [
    "UPDATE canonical_by_ein_year SET filing_id='amended'",
    "UPDATE returns SET source_file='different.xml'",
    "UPDATE grants SET business_name_line2_txt='Hospital'",
    "UPDATE grants SET cash_grant_amt=NULL, non_cash_assistance_amt=0",
    "UPDATE grants SET us_zip_cd='45215'",
])
def test_index_is_not_a_substitute_for_canonical_source(source, change):
    db, path, record = source
    path.write_bytes(xml())
    (path.parent / "different.xml").write_bytes(xml())
    db.execute(change)
    db.execute("PRAGMA query_only=ON")
    proof = collect(db, db, path.parent, record, {})
    assert proof["attempts"] == 1 and not proof["verified"] and proof["unverified"] == [EIN]


@pytest.mark.parametrize("large", [False, True])
def test_ambiguous_or_misplaced_rows_fail_closed(source, large):
    db, path, record = source
    db.execute("PRAGMA query_only=ON")
    row, = candidates(db, record, {})[0][EIN]
    raw = xml(large=large)
    padded = ENTRY.replace(EIN, " " + EIN + " ")
    duplicate = ENTRY.replace("</CashGrantAmt>", "</CashGrantAmt><CashGrantAmt>900</CashGrantAmt>")
    repeated = ENTRY.replace("</RecipientEIN>", "</RecipientEIN><RecipientEIN>314513291</RecipientEIN>")
    wrong = raw.replace(b"<ReturnData>", b"<Else>").replace(b"</ReturnData>", b"</Else>")
    wrapped = wrong.replace(b"<Else>", b"<ReturnData><Else>").replace(b"</Else>", b"</Else></ReturnData>")
    for malformed in (xml(duplicate, large=large), xml(repeated, large=large),
                      xml(padded, large=large), xml(ENTRY + padded, large=large),
                      raw.replace(DONOR.encode(), b" " + DONOR.encode() + b" "),
                      raw.replace(b"</TaxYr>", b"</TaxYr><TaxYr>2012</TaxYr>"),
                      wrong, wrapped, raw[:-9]):
        path.write_bytes(malformed)
        assert verify(db, path.parent, row) is None
