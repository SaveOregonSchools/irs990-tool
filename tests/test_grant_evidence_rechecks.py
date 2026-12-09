"""Regression tests for evidence learned in successive rounds of one staging update."""

from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

import backfill_grant_filer_identities as backfill
import grant_evidence_rechecks as rechecks
import grant_filer_names as filer
import grant_identity_conflicts as conflicts
import grant_resolver_updates as updates
import rebuild_irs990_slim_clean as loader
import resolve_grant_recipients as resolver
from test_incremental_grant_matching import clone_fixture, raw_main


TRUST = "333333333"
SCHOOL = "444444444"
PLAN = "555555555"


def chain_fixture(root, ordinary=48):
    root = Path(root)
    originals = root / "originals"
    originals.mkdir()
    prior, staged = root / "prior.db", root / "staged.db"
    raw_main(prior)
    for fid, ein, first, second, alias, address in (
        ("trust", TRUST, "Union Benefits Trust", "", "", "61 Hall St"),
        ("school", SCHOOL, "Coastal Research University", "Old Coastal Unit", "Harbor Clinic", "110 Broadway"),
        ("plan", PLAN, "Seafarers Retirement Plan", "", "Island Scholars", "76 Bridge Rd"),
    ):
        line = f"<BusinessNameLine2Txt>{second}</BusinessNameLine2Txt>" if second else ""
        dba = f"<DoingBusinessAsNm><BusinessNameLine1Txt>{alias}</BusinessNameLine1Txt></DoingBusinessAsNm>" if alias else ""
        subtype = "<Organization501c3Ind>X</Organization501c3Ind>" if ein == SCHOOL else '<Organization501cInd organization501cTypeTxt="9">X</Organization501cInd>'
        (originals / (fid + ".xml")).write_text(f"""<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2023</TaxYr>
          <Filer><EIN>{ein}</EIN><BusinessName><BusinessNameLine1Txt>{first}</BusinessNameLine1Txt>{line}</BusinessName>{dba}
          <USAddress><AddressLine1Txt>{address}</AddressLine1Txt><CityNm>Salem</CityNm>
          <StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>97301</ZIPCd></USAddress></Filer></ReturnHeader>
          <ReturnData><IRS990>{subtype}</IRS990></ReturnData></Return>""", encoding="utf-8")

    with closing(sqlite3.connect(prior)) as c:
        c.row_factory = sqlite3.Row
        loader.load_data(c, [originals], workers=1, chunksize=1, commit_every=1)
        c.execute(f"DELETE FROM {filer.TABLE}")
        c.execute(f"DELETE FROM {filer.FACTS}")
        c.executemany("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,cash_grant_amt)
                         VALUES(?,'grantor',?,?,?)""",
                      [(20, PLAN, "Harbor Clinic", 4000000), (21, "", "Island Scholars", 2400000),
                       (22, "", "Old Coastal Unit", 3200000)])
        c.executemany("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,cash_grant_amt)
                         VALUES(?,'grantor','111111111','Original Recipient',12000)""",
                      ((1000 + i,) for i in range(ordinary)))
        loader.rebuild_canonical(c)
        c.commit()
    resolver.main(["--db", str(prior), "--full-refresh", "--track-updates"])
    clone_fixture(prior, staged)
    with closing(sqlite3.connect(staged)) as c:
        c.execute("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,us_address_line1_txt,
                     us_city_nm,us_state_abbreviation_cd,us_zip_cd,ircsection_desc,cash_grant_amt)
                     VALUES(30,'grantor',?,'Coastal Research University','110 Broadway','Salem','OR','97301','501(c)(3)',5200000)""", (TRUST,))
        c.commit()
    return prior, staged, originals


def test_cascading_aliases_match_full_refresh_and_leave_unrelated_grants_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(resolver, "now_stamp", lambda: "old")
    prior, stage, xml = chain_fixture(tmp_path)
    full = tmp_path / "full.db"
    clone_fixture(stage, full)

    args = ["--db", str(stage), "--update-from", str(prior), "--filed-xml-root", str(xml), "--min-free-gib", "0", "--batch-size", "1"]
    failing = xml / "plan.xml"
    original = failing.read_bytes()
    failing.write_bytes(original.replace(b"Seafarers", b"Different"))
    with pytest.raises(ValueError, match="differs"):
        resolver.main(args)
    with closing(sqlite3.connect(stage)) as c:
        assert not c.execute(f"SELECT 1 FROM {filer.FACTS}").fetchone()
        assert not c.execute(f"SELECT 1 FROM {conflicts.COMPARISONS}").fetchone()
        assert not c.execute(f"SELECT 1 FROM {resolver.RESOLVED_TABLE} WHERE grant_id=30").fetchone()
    failing.write_bytes(original)

    scans, attempts = Counter(), Counter()
    pairs, match, apply = updates.paired_rows, resolver.resolve_with_options, backfill.FilingDiscoveries.apply
    def count_pairs(old, new, sql, key, *args, **kwargs):
        scans[key] += 1
        return pairs(old, new, sql, key, *args, **kwargs)

    def count_match(row, *args, **kwargs):
        attempts[row["grant_id"]] += 1
        return match(row, *args, **kwargs)

    def count_round(self):
        scans["evidence"] += 1
        return apply(self)

    with monkeypatch.context() as opt:
        opt.setattr(resolver, "now_stamp", lambda: "updated")
        opt.setattr(updates, "paired_rows", count_pairs)
        opt.setattr(resolver, "resolve_with_options", count_match)
        opt.setattr(backfill.FilingDiscoveries, "apply", count_round)
        # Every occupied hash bucket collides. Final lookups must still be exact.
        opt.setattr(rechecks, "_BUCKET_MASK", 0)
        resolver.main(args)
    assert scans["grant_id"] == 1 and scans["evidence"] >= 2
    assert attempts[20] and attempts[21] and attempts[22] and attempts[30]
    assert not any(gid >= 1000 for gid in attempts)
    resolver.main(["--db", str(full), "--full-refresh", "--track-updates", "--filed-xml-root", str(xml), "--min-free-gib", "0"])
    fields = ",".join(name for name in resolver.FIELDNAMES if name != "processed_at")
    with closing(sqlite3.connect(stage)) as c, closing(sqlite3.connect(full)) as ref:
        read = f"SELECT {fields} FROM {resolver.RESOLVED_TABLE} ORDER BY grant_id"
        assert c.execute(read).fetchall() == ref.execute(read).fetchall()
        for table in (filer.FACTS, filer.TABLE, conflicts.COMPARISONS):
            assert sorted(c.execute(f"SELECT * FROM {table}")) == sorted(ref.execute(f"SELECT * FROM {table}"))
        assert c.execute(f"SELECT processed_at FROM {resolver.RESOLVED_TABLE} WHERE grant_id=1000").fetchone() == ("old",)
        assert c.execute(f"SELECT resolved_ein FROM {resolver.RESOLVED_TABLE} WHERE grant_id=21").fetchone() == (PLAN,)
        assert c.execute(f"SELECT resolved_ein FROM {resolver.RESOLVED_TABLE} WHERE grant_id=22").fetchone() == ("",)
        checkpoint = c.execute(f"SELECT * FROM {updates.TABLE}").fetchall()
    resolver.main(args)
    with closing(sqlite3.connect(stage)) as c:
        assert c.execute(f"SELECT * FROM {updates.TABLE}").fetchall() == checkpoint


def test_new_comparison_and_donor_use_only_indexed_grants(tmp_path, monkeypatch):
    path = tmp_path / "indexed.db"
    raw_main(path)
    with closing(sqlite3.connect(path)) as c:
        c.execute("INSERT INTO returns(filing_id,ein,org_name,tax_year) VALUES('second','909090909','Another donor',2024)")
        c.executemany("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt)
                         VALUES(?,?,?,?)""", [
            (10, "grantor", TRUST, "Original Recipient"), (11, "grantor", TRUST, "Different Payee"),
            (12, "second", PLAN, "Original Recipient"), (13, "second", "", "Other"),
        ])
        loader.rebuild_canonical(c)
        c.commit()
    resolver.main(["--db", str(path), "--full-refresh"])
    def unexpected_scan(*args):
        pytest.fail("No organization lookup changed, so the raw recipient index is unnecessary")
    monkeypatch.setattr(rechecks, "GrantLookupBlocks", unexpected_scan)
    with closing(resolver.connect(str(path), readonly=True)) as c:
        sample = c.execute(resolver.grant_sql(False, 10, 10)[0], (10, 10)).fetchone()
        delta = rechecks.EvidenceChanges({resolver.comparison_key(sample)}, {"second"})
        checks = rechecks.DiscoveredGrantChecks()
        rows = list(checks.rows(c, resolver.OrgIndex(enable_fuzzy=False), delta, filed_context=True))
        assert [r["grant_id"] for r in rows] == [10, 12]


def test_remote_competitor_and_shortened_payment_street_are_rechecked(tmp_path):
    path = tmp_path / "remote.db"
    raw_main(path)
    with closing(sqlite3.connect(path)) as c:
        c.executemany("""INSERT INTO returns(filing_id,ein,org_name,us_address_line1,city,state,zip,tax_year)
                         VALUES(?,?,?,'10 Main Street','Salem','OR','97301',2024)""", [
            ("new", TRUST, "New Filed Organization"), ("nearby", SCHOOL, "Campus Neighbor")])
        c.executemany("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,us_address_line1_txt)
                         VALUES(?,'grantor',?,?,'Student Center')""", [
            (20, PLAN, "Distant School of Medicine"), (21, SCHOOL, "Abbreviated Local Label"),
            (22, PLAN, "Unrelated Payment")])
        loader.rebuild_canonical(c)
        c.commit()
    resolver.main(["--db", str(path), "--full-refresh"])
    with closing(resolver.connect(str(path), readonly=True)) as c:
        idx = resolver.build_org_index(c, enable_fuzzy=False)
        sample = c.execute(resolver.grant_sql(False, 20, 20)[0], (20, 20)).fetchone()
        idx.comparisons[resolver.comparison_key(sample)] = {TRUST}
        delta = rechecks.EvidenceChanges(set(), set())
        delta.facts.add(TRUST, "NEW FILED ORGANIZATION", "10 MAIN ST", "SALEM", "OR", "97301")
        actual = [r["grant_id"] for r in rechecks.DiscoveredGrantChecks().rows(c, idx, delta, filed_context=True)]
        assert 20 in actual and 21 in actual and 22 not in actual
