"""Isolated canonical-return fixtures for limited footprint disclosures."""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from grant_review_footprint import collect

EIN = "723561948"
PAYEE = "Example Health"
SITE = "NY10004|NEW YORK|50 BROAD ST STE 1937"


def address(street):
    return f"""<USAddress><AddressLine1Txt>{street}</AddressLine1Txt>
        <CityNm>New York</CityNm><StateAbbreviationCd>NY</StateAbbreviationCd>
        <ZIPCd>10004</ZIPCd></USAddress>"""


@pytest.fixture
def sources(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE returns(filing_id TEXT PRIMARY KEY,source_file,ein,tax_year);
        CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id,PRIMARY KEY(ein,tax_year));
        """)

        def add(year, street="10 Different Street", name=PAYEE, form="", schedule="",
                header=EIN, canonical=True, prefix=""):
            fid = prefix + str(year)
            source = tmp_path / (fid + ".xml")
            source.write_text(f"""<Return xmlns="urn:irs"><ReturnHeader><TaxYr>{year}</TaxYr>
                <Filer><EIN>{header}</EIN><BusinessName><BusinessNameLine1Txt>{name}</BusinessNameLine1Txt>
                </BusinessName>{address(street)}</Filer></ReturnHeader>
                <ReturnData><IRS990>{form}</IRS990>{schedule}</ReturnData></Return>""")
            db.execute("INSERT INTO returns VALUES(?,?,?,?)", (fid, source.name, EIN, year))
            if canonical:
                db.execute("INSERT INTO canonical_by_ein_year VALUES(?,?,?)", (EIN, year, fid))
            return source

        row = dict(input=dict(name=PAYEE, place=SITE, eids=[EIN], years=[2018, 2020, 2022]))
        yield db, tmp_path, row, add


def test_historical_match_role_and_exact_contact_sites(sources):
    db, root, row, add = sources
    add(2018, "50 Broad Street NO 1937")
    add(2020, "50 Broad St #1937", name="Example Justice")
    addr = address("50 Broad Street Suite 1937")
    add(2022, form=addr + "<BooksInCareOfDetail>" + addr + "</BooksInCareOfDetail>")
    before = deepcopy(row)
    db.execute("PRAGMA query_only=ON")
    assert collect(db, root, row, [EIN])[EIN] == [
        dict(filing="2022", year=2022, kind="books_site"),
        dict(filing="2022", year=2022, kind="contact_site"),
        dict(filing="2020", year=2020, kind="former_site"),
        dict(filing="2018", year=2018, kind="historical_name_site"),
    ]
    assert before == row


def test_role_requires_explicit_schedule_and_other_ein(sources):
    db, root, row, add = sources
    schedule = """<IRS990ScheduleA><SupportingOrganization509a3Ind>X</SupportingOrganization509a3Ind>
      <SupportedOrgInformationGrp><EIN>417259631</EIN></SupportedOrgInformationGrp></IRS990ScheduleA>"""
    add(2018, form="<FormationYr>2019</FormationYr>", schedule=schedule.replace("417259631", EIN))
    add(2020, schedule=schedule.replace(">X<", ">false<"))
    add(2022, form="<FormationYr>2020</FormationYr>", schedule=schedule)
    assert collect(db, root, row, [EIN])[EIN] == [
        dict(filing="2022", year=2022, kind="formed_later"),
        dict(filing="2022", year=2022, kind="supporting_organization"),
    ]


@pytest.mark.parametrize("street", ["50 Broad St", "50 Broad St STE 1938", "50 Broad St APT 1937"])
def test_no_bad_units_unverified_headers_or_unrelated_addresses(sources, street):
    db, root, row, add = sources
    yes = "50 Broad St STE 1937"
    add(2018, yes, header="417259631", form=address(yes))
    add(2020, yes, canonical=False, prefix="old")
    add(2020, street, form=address(street) + "<Preparer>" + address(yes) + "</Preparer>")
    add(2021, yes)
    add(2022, yes).write_text("<bad/>")
    assert collect(db, root, row, [EIN]) == {EIN: []}
    row["input"]["target_donors"] = [EIN]
    assert collect(db, root, row, [EIN, "417259631"]) == {}
    with pytest.raises(ValueError):
        collect(db, root, row, ["41725963" + str(i) for i in range(5)])
