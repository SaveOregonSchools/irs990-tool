"""The pilot uses candidate source headers, never a stored matching outcome."""

import io
import json
import sqlite3
from contextlib import closing

import pytest

import grant_pilot_headers as headers

EIN = "301234567"
OTHER = "401234567"


def xml(second="FOUNDATION", alias="", ein=EIN, year=2022):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <Return xmlns="http://www.irs.gov/efile">
      <ReturnHeader>
        <TaxYr>{year}</TaxYr>
        <Filer><EIN>{ein}</EIN>
          <BusinessName><BusinessNameLine1Txt>Cascadia Hospital</BusinessNameLine1Txt>
          <BusinessNameLine2Txt>{second}</BusinessNameLine2Txt></BusinessName>
          {alias}
          <USAddress><AddressLine1Txt>14 Main Street</AddressLine1Txt>
          <AddressLine2Txt>Suite 8</AddressLine2Txt><CityNm>Portland</CityNm>
          <StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>97205</ZIPCd></USAddress>
        </Filer>
      </ReturnHeader>
      <ReturnData><IRS990><DBANm>NOT A HEADER</DBANm></IRS990></ReturnData>
    </Return>"""


@pytest.fixture
def sources(tmp_path):
    with closing(sqlite3.connect(":memory:")) as main:
        main.row_factory = sqlite3.Row
        main.execute("CREATE TABLE returns(filing_id TEXT PRIMARY KEY,source_file,ein,tax_year)")
        root = tmp_path / "xml"
        root.mkdir()
        yield main, root


def add(sources, name, content, stem=None, outside=False):
    main, root = sources
    path = (root.parent if outside else root) / f"{stem or name}.xml"
    if content:
        path.write_text(content, encoding="utf8")
    main.execute("INSERT INTO returns VALUES(?,?,?,?)", (name, str(path), EIN, 2022))


def case(filing="one", alias="FOUNDATION", ein=EIN):
    data = dict(filing=filing, year=2022, place="OR97205|PORTLAND|14 MAIN ST")
    rows = [
        dict(**data, kind="returns_org_name", name="Cascadia Hospital"),
        dict(**data, kind="returns_dba_name", name="FOUNDATION"),
    ]
    return {
        "input": {"aliases": {ein: alias}},
        "facts": {"candidates": {ein: {"returns": rows, "bmf": [], "omitted": {}}}},
    }


def test_single_header_used_for_multiple_records_and_continuation(sources, monkeypatch):
    main, root = sources
    add(sources, "one", xml())
    main.execute("PRAGMA query_only=1")
    audit = {"first": case(), "second": case()}
    reads = []
    original = headers._read_header

    def count(stream):
        reads.append(stream.name)
        return original(stream)

    monkeypatch.setattr(headers, "_read_header", count)
    proof = headers.confirm_headers(main, root, audit)
    assert len(reads) == 1
    assert json.loads(json.dumps(proof)) == {
        "one": dict(name="Cascadia Hospital FOUNDATION", dba="", path="one.xml",
                    issue="", place="OR97205|PORTLAND|14 MAIN ST STE 8", year=2022, ein=EIN)
    }
    for entry in audit.values():
        assert entry["input"]["aliases"] == {}
        assert entry["facts"]["candidates"][EIN]["returns"] == [
            dict(name="Cascadia Hospital FOUNDATION", place=proof["one"]["place"],
                 filing="one", year=2022, kind="returns_org_name")
        ]


def test_explicit_dba_and_register_alias_stay_supported(sources):
    main, root = sources
    alias = """<DoingBusinessAsName><BusinessNameLine1Txt>River</BusinessNameLine1Txt>
        <BusinessNameLine2Txt>Clinic</BusinessNameLine2Txt></DoingBusinessAsName>"""
    add(sources, "one", xml(alias=alias))
    audit = {"a": case(alias="RIVER CLINIC"), "b": case(alias="Cascadia West")}
    audit["b"]["facts"]["candidates"][EIN]["bmf"] = [dict(kind="bmf_sort_name", name="Cascadia West")]
    proof = headers.confirm_headers(main, root, audit)
    assert proof["one"]["dba"] == "River Clinic"
    assert audit["a"]["input"]["aliases"][EIN] == "River Clinic"
    assert audit["b"]["input"]["aliases"][EIN] == "Cascadia West"
    assert audit["a"]["facts"]["candidates"][EIN]["returns"][1]["kind"] == "returns_dba_name"


def test_fail_closed_for_stale_files_wrong_id_bad_bindings_and_dtd(sources):
    main, root = sources
    add(sources, "missing", None)
    add(sources, "bad_ein", xml(ein=OTHER))
    add(sources, "bad_year", xml(year=2023))
    add(sources, "wrong_id", xml(), stem="different")
    add(sources, "outside", xml(), outside=True)
    add(sources, "corrupt", "<Return><ReturnHeader></bad>")
    add(sources, "dtd", "<!DOCTYPE Return><Return><ReturnHeader/></Return>")
    add(sources, "stale", xml())
    expected = {
        "missing": "missing_xml", "absent": "missing_source", "bad_ein": "ein_mismatch",
        "bad_year": "year_mismatch", "wrong_id": "unexpected_xml_path",
        "outside": "unexpected_xml_path", "corrupt": "unreadable_xml",
        "dtd": "unexpected_dtd", "stale": "candidate_mismatch",
    }
    audit = {k: case(k) for k in expected}
    audit["second"] = case("stale", ein=OTHER)
    proof = headers.confirm_headers(main, root, audit)
    assert {k: x["issue"] for k, x in proof.items()} == expected
    for x in audit.values():
        c = next(iter(x["facts"]["candidates"].values()))
        assert not c["returns"]
        assert c["omitted"]["unverified_headers"] == 1
        assert not x["input"]["aliases"]


def test_bounded_header_read_stops_before_large_body():
    raw = xml().replace("<ReturnData>", "<ReturnData>" + "x" * 1000000)
    stream = io.BytesIO(raw.encode())
    doc = headers._read_header(stream)
    assert stream.tell() <= 8192
    assert doc.find("ReturnHeader/Filer/EIN").text == EIN
    assert doc.find("ReturnData") is None
    with pytest.raises(ValueError, match="oversized_header"):
        headers._read_header(io.BytesIO(b"<Return><ReturnHeader>" + b" " * 300000))
