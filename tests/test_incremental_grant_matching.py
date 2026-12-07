import csv
import hashlib
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

import grant_ai_assist_v1 as ai
import grant_ai_batch_worker as worker
import grant_candidate_reuse as reuse
import grant_review_evidence as evidence
import audit_grant_review_archive as archive_audit
import plan_grant_update as planner
import rebuild_irs990_slim_clean as loader
import resolve_grant_recipients as resolver
import stage_grant_update as stage
import grant_filer_names
import grant_resolver_updates


@pytest.fixture(autouse=True)
def restore_sidecar_configuration(monkeypatch):
    for name in ("GRANT_WORK_DB_PATH", "GRANT_WORK_SIDECAR_ENABLED", "ORG_IDENTITY_TABLE",
                 "ORG_TOKEN_TABLE", "ORG_IDENTITY_FTS_TABLE", "SIG_TABLE", "SIG_GRANT_TABLE",
                 "CAND_TABLE", "CAND_RUN_TABLE"):
        monkeypatch.setattr(ai, name, getattr(ai, name))


def workspace(root, updated=False):
    root.mkdir()
    main, work = root / "main.db", root / "work.db"
    ai.configure_grant_work_sidecar(str(main), str(work))
    with closing(ai.connect(str(main))) as conn:
        ai.create_identity_schema(conn, create_fts=False)
        ai.create_signature_schema(conn)
        # Reverse the row IDs on release two, including ties in every lookup.
        identities = [
            ("111111111", "North Harbor", "1 Sea RD"),
            ("111111111", "Harbor North", "1 Sea RD"),
            ("222222222", "Copper Valley", ""),
            ("333333333", "Fixed Entity", ""),
            ("777777777", "Fixed Entity", ""),
        ]
        if updated:
            identities += [("555555555", "North Harbor", "77 Shore"), ("888888888", "Indigo Pine", "")]
            identities.reverse()
        else:
            identities.append(("444444444", "Former Entity", ""))
        for ein, name, street in identities:
            row = ai.make_identity_row(ein=ein, legal_name=name, street=street, city="SALEM", state="OR",
                                       zip_value="97301", source="bmf_name", source_rank=20, source_detail="fixture")
            ai.insert_identity_batch(conn, [row])
        ai.create_identity_indexes(conn, include_fts_rebuild=False)
        recipients = {"unchanged": "Fixed Entity", "ambiguous": "North Harbor",
                      "removed": "Former Entity", "old_empty": "Periwinkle", "tokens": "Indigo Pines",
                      "token_keep": "Copper Valleys", "address": "Harbor View", "same_hash": "No Longer"}
        if updated:
            recipients.update(added="New Recipient", same_hash="Fixed Entity")
        for ix, (key, name) in enumerate(recipients.items(), 1):
            street = "77 Shore" if key == "address" else ""
            sig = ai.SigAgg(key, "", name, ai.normalize_name(name), street, ai.normalize_address(street),
                            "SALEM", "OR", "97301", "US", grant_count=1, total_amount=500 if updated else 100)
            ai.insert_signature_batch(conn, [sig], [(key, ix)])
    return main, work


def generate(db, mode, *flags):
    main, work = db
    ai.configure_grant_work_sidecar(str(main), str(work))
    scope = ["--full-refresh"] if mode == "fast" else ["--queue-status", "no_candidates"]
    args = ai.build_parser().parse_args(["generate-candidates", "--db", str(main), "--work-db", str(work),
                                         "--candidate-mode", mode, "--commit-every", "2", *scope, *map(str, flags)])
    ai.cmd_generate_candidates(args)


def snapshot(db):
    with closing(sqlite3.connect(db)) as conn:
        columns = ",".join("c." + k for k in reuse.CANDIDATE_COLUMNS)
        candidates = list(conn.execute(f"SELECT {columns}, i.identity_key FROM grant_recipient_ai_candidate c "
                                       "JOIN org_identity i ON c.identity_id=i.identity_id ORDER BY signature_hash,candidate_rank"))
        queues = list(conn.execute("SELECT signature_hash,candidate_count,ai_queue_status,candidate_generation_phase "
                                   "FROM grant_recipient_signature ORDER BY signature_hash"))
        return candidates, queues


def test_changed_release_equals_full_refresh_and_reuses_empty_results(tmp_path, monkeypatch):
    prior = workspace(tmp_path / "old")
    target = workspace(tmp_path / "incremental", updated=True)
    reference = workspace(tmp_path / "full", updated=True)
    for db in (prior, reference):
        for mode in ("fast", "balanced"):
            generate(db, mode, "--stable-order")
    before = snapshot(prior[1])
    looked_up = []
    original = ai.get_candidate_identity_rows
    def spy(conn, signature, **options):
        looked_up.append((signature["signature_hash"], options["candidate_mode"]))
        return original(conn, signature, **options)
    monkeypatch.setattr(ai, "get_candidate_identity_rows", spy)
    for mode in ("fast", "balanced"):
        generate(target, mode, "--reuse-work-db", prior[1])
    actual = snapshot(target[1])
    assert actual == snapshot(reference[1])
    assert before == snapshot(prior[1])
    assert not {"unchanged", "old_empty", "token_keep"}.intersection(key for key, _ in looked_up)
    assert {("added", "fast"), ("tokens", "balanced"), ("removed", "fast"),
            ("ambiguous", "fast"), ("address", "fast"), ("same_hash", "fast")} <= set(looked_up)
    assert ("tokens", "fast") not in looked_up
    assert dict((key, count) for key, count, *_ in actual[1])["tokens"] > 0
    assert dict((key, count) for key, count, *_ in actual[1])["old_empty"] == 0
    old_ids = [row[3] for row in before[0] if row[0] == "unchanged"]
    new_ids = [row[3] for row in actual[0] if row[0] == "unchanged"]
    assert old_ids and old_ids != new_ids


def test_candidate_reuse_rejects_stale_evidence_before_touching_target(tmp_path):
    prior, target = workspace(tmp_path / "old"), workspace(tmp_path / "new")
    for mode in ("fast", "balanced"):
        generate(prior, mode)
    with pytest.raises(ValueError, match="stable-order"):
        generate(target, "fast", "--reuse-work-db", prior[1])
    for mode in ("fast", "balanced"):
        generate(prior, mode, "--stable-order")
    with pytest.raises(ValueError, match="settings"):
        generate(target, "fast", "--reuse-work-db", prior[1], "--min-candidate-score", "99")
    with pytest.raises(ValueError, match="separate"):
        generate(prior, "fast", "--reuse-work-db", prior[1])
    with closing(sqlite3.connect(prior[1])) as conn:
        conn.execute("UPDATE grant_recipient_ai_candidate SET candidate_name='stale'")
        conn.commit()
    with pytest.raises(ValueError, match="candidate rows have changed"):
        generate(target, "fast", "--reuse-work-db", prior[1])
    with closing(sqlite3.connect(target[1])) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='grant_recipient_ai_candidate'").fetchone()


def test_candidate_text_keeps_unicode_whitespace_and_non_whitespace_distinct():
    assert ai.clean_text("\t Fonds\u00a0 \u2003de\r\nMontréal \u2029") == "Fonds de Montréal"
    assert ai.clean_text("A\u200bB") == "A\u200bB"
    assert ai.clean_text(None) == ai.clean_text(0) == ""
    assert ai.clean_text(42) == "42"


def test_candidate_receipt_bytes_match_existing_releases():
    rows = [
        ("SIG_é", "balanced", 2),
        (None, "St. Mary's\n基金", 0.0, -0.0, ("OR", "97\t301")),
    ]
    original = hashlib.sha256()
    optimized = hashlib.sha256()
    for row in rows:
        serialized = json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        original.update(serialized.encode("utf-8") + b"\n")
        reuse.add_to_digest(optimized, row)
    assert optimized.digest() == original.digest()
    with pytest.raises(ValueError):
        reuse.add_to_digest(optimized, [float("nan")])


def test_file_sorted_identity_profiles_preserve_the_original_certificate(tmp_path):
    main, work = workspace(tmp_path / "unicode")
    with closing(ai.connect(str(main))) as conn:
        conn.execute("DELETE FROM grant_work.org_identity_token")
        ids = [row[0] for row in conn.execute("SELECT identity_id FROM grant_work.org_identity ORDER BY identity_id")]
        conn.executemany("INSERT INTO grant_work.org_identity_token(identity_id,token,state,zip5) VALUES(?,?,?,?)", [
            (ids[-1], 'École\n"Est"', None, "00008"), (ids[-1], "A\\B", "OR", None),
            (ids[0], "Ä", "", "00000"), (ids[0], "a", "NJ", ""),
        ])
        conn.commit()
        def scan(storage):
            conn.execute("PRAGMA temp_store=" + storage)
            digest = hashlib.sha256()
            rows = list(reuse.identity_profiles(conn, digest))
            return rows, digest.hexdigest()
        reference = scan("MEMORY")
        assert any(not tokens for _, _, tokens in reference[0])
        assert scan("FILE") == reference
        class WithoutJson:
            def execute(self, sql):
                if "json_group_array" in sql:
                    raise sqlite3.OperationalError("no such function: json_group_array")
                return conn.execute(sql)

        digest = hashlib.sha256()
        assert (list(reuse.identity_profiles(WithoutJson(), digest)), digest.hexdigest()) == reference


def test_adjudication_estimate_matches_exported_packets_and_preserves_existing_output(tmp_path, capsys):
    main, work = workspace(tmp_path / "eligibility", updated=True)
    generate((main, work), "fast", "--stable-order")
    generate((main, work), "balanced", "--stable-order")
    with closing(ai.connect(str(main))) as conn:
        ai.create_decision_schema(conn)
        keys = [r[0] for r in conn.execute(f"SELECT signature_hash FROM {ai.SIG_TABLE} WHERE candidate_count>0 ORDER BY signature_hash")]
        assert len(keys) >= 5
        conn.execute(f"UPDATE {ai.SIG_TABLE} SET total_amount=55.25")
        conn.executemany(f"UPDATE {ai.SIG_TABLE} SET total_amount=?,grant_count=? WHERE signature_hash=?",
                         [(100.25, 2, keys[0]), (400, 3, keys[1]), (300, 4, keys[2]), (250, 5, keys[3])])
        conn.execute(f"UPDATE {ai.SIG_TABLE} SET recipient_name='See attached schedule' WHERE signature_hash=?", (keys[1],))
        conn.execute(f"UPDATE {ai.SIG_TABLE} SET reported_ein=(SELECT ein FROM {ai.CAND_TABLE} WHERE signature_hash=? ORDER BY candidate_rank LIMIT 1) WHERE signature_hash=?",
                     (keys[2], keys[2]))
        conn.commit()
    held = tmp_path / "archive.csv"
    held.write_text("signature_hash,hold_for_archive_review\n" + keys[3] + ",1\n", encoding="utf8")
    folder = tmp_path / "untouched"
    folder.mkdir()
    existing = folder / "adjudication_packets_000001.jsonl"
    existing.write_bytes(b"prior packet output")
    base = ["export-adjudication-batches", "--db", str(main), "--work-db", str(work), "--review-holds-csv", str(held)]
    parser = ai.build_parser()
    capsys.readouterr()
    variants = ([], ["--include-nonadjudicable-placeholders", "--include-reported-ein-shortcut-eligible", "--max-total-amount", "350", "--limit", "5"])
    for i, flags in enumerate(variants):
        args = parser.parse_args([*base, *flags, "--out-dir", str(folder), "--overwrite", "--estimate-thresholds", "401", "0", "100.25"])
        ai.cmd_export_adjudication_batches(args)
        report = json.loads(capsys.readouterr().out)["thresholds"]
        assert [row["inclusive_minimum"] for row in report] == [0, 100.25, 401]
        for j, row in enumerate(report):
            out = tmp_path / f"export-{i}-{j}"
            args = parser.parse_args([*base, *flags, "--min-total-amount", str(row["inclusive_minimum"]), "--out-dir", str(out)])
            ai.cmd_export_adjudication_batches(args)
            packets = [json.loads(line)["input"]["grant_recipient_signature"] for path in out.glob("*.jsonl") for line in path.read_text(encoding="utf8").splitlines()]
            assert row["eligible_signatures"] == len(packets)
            assert row["associated_grants"] == sum(p["grant_count"] for p in packets)
            assert float(row["represented_dollars"]) == sum(p["total_amount"] for p in packets)
            assert all(p["signature_hash"] != keys[3] for p in packets)
            capsys.readouterr()
        assert report[0]["eligible_signatures"] > report[-1]["eligible_signatures"] == 0
    assert existing.read_bytes() == b"prior packet output"
    assert list(folder.iterdir()) == [existing]
    args = parser.parse_args([*base, "--out-dir", str(folder), "--max-candidates", "0", "--estimate-thresholds", "0"])
    ai.cmd_export_adjudication_batches(args)
    assert json.loads(capsys.readouterr().out)["thresholds"][0]["eligible_signatures"] == 0
    for invalid in ("-1", "nan", "inf"):
        args = parser.parse_args([*base, "--out-dir", str(folder), "--estimate-thresholds", invalid])
        with pytest.raises(ValueError, match="nonnegative"):
            ai.cmd_export_adjudication_batches(args)


def test_incremental_ai_export_uses_changed_evidence_and_grant_membership(tmp_path, capsys):
    prior, prior_work = tmp_path / "reviewed.db", tmp_path / "reviewed-work.db"
    main, work = tmp_path / "current.db", tmp_path / "current-work.db"
    ai.configure_grant_work_sidecar(str(prior), str(prior_work))
    names = ("stable", "metadata", "reopened", "representative", "rank", "drop_candidate", "grant_swap",
             "new_group", "first_pass", "candidate_address", "decided", "held", "total", "added_candidate")
    with closing(ai.connect(str(prior))) as conn:
        ai.create_signature_schema(conn)
        ai.create_candidate_schema(conn)
        ai.create_decision_schema(conn)
        for number, name in enumerate(names):
            if name == "new_group":
                continue
            conn.execute(f"INSERT INTO {ai.SIG_TABLE}(signature_hash,recipient_name,grant_count,total_amount) VALUES (?,?,1,100)", (name, name))
            conn.execute(f"INSERT INTO {ai.SIG_GRANT_TABLE} VALUES (?,?)", (name, number))
            conn.executemany(f"INSERT INTO {ai.CAND_TABLE} (signature_hash,candidate_id,candidate_rank,ein,candidate_name) VALUES (?,?,?,?,?)",
                             [(name, "C1", 1, "111111111", "North"), (name, "C2", 2, "222222222", "South")])
        conn.executemany(f"INSERT INTO {ai.DECISION_TABLE} (signature_hash) VALUES (?)", [("reopened",), ("decided",)])
        conn.commit()
    clone_fixture(prior, main)
    clone_fixture(prior_work, work)
    ai.configure_grant_work_sidecar(str(main), str(work))
    stamp = [p.read_bytes() for p in (prior, prior_work)]
    with closing(ai.connect(str(main))) as conn:
        conn.execute(f"DELETE FROM {ai.DECISION_TABLE} WHERE signature_hash='reopened'")
        conn.execute(f"UPDATE {ai.SIG_TABLE} SET sample_purpose='medical research' WHERE signature_hash='representative'")
        conn.execute(f"UPDATE {ai.CAND_TABLE} SET candidate_rank=3-candidate_rank WHERE signature_hash='rank'")
        conn.execute(f"DELETE FROM {ai.CAND_TABLE} WHERE signature_hash='drop_candidate' AND candidate_id='C2'")
        conn.execute(f"INSERT INTO {ai.CAND_TABLE} (signature_hash,candidate_id,candidate_rank,ein) VALUES ('added_candidate','C3',3,'333333333')")
        conn.execute(f"UPDATE {ai.SIG_GRANT_TABLE} SET grant_id=77777 WHERE signature_hash='grant_swap'")
        conn.execute(f"UPDATE {ai.SIG_TABLE} SET first_pass_warning_flags='changed' WHERE signature_hash='first_pass'")
        conn.execute(f"UPDATE {ai.CAND_TABLE} SET street='Other street' WHERE signature_hash='candidate_address'")
        conn.execute(f"UPDATE {ai.SIG_TABLE} SET total_amount=150 WHERE signature_hash IN ('total','decided','held')")
        conn.execute(f"UPDATE {ai.CAND_TABLE} SET identity_id=400,created_at='new timestamp' WHERE signature_hash='metadata'")
        conn.execute(f"UPDATE {ai.SIG_TABLE} SET candidate_generation_run_id='new run' WHERE signature_hash='metadata'")
        conn.execute(f"INSERT INTO {ai.SIG_TABLE} (signature_hash,recipient_name,grant_count,total_amount) VALUES ('new_group','New Recipient',1,100)")
        conn.execute(f"INSERT INTO {ai.SIG_GRANT_TABLE} VALUES ('new_group',1234)")
        conn.execute(f"INSERT INTO {ai.CAND_TABLE} (signature_hash,candidate_id,candidate_rank,ein) VALUES ('new_group','C1',1,'111111111')")
        conn.commit()
    holds = tmp_path / "holds.csv"
    holds.write_text("signature_hash,hold_for_archive_review\nheld,1\n", encoding="utf8")
    common_flags = ["export-adjudication-batches", "--db", str(main), "--work-db", str(work), "--review-holds-csv", str(holds)]
    incremental = ["--changed-since", str(prior), str(prior_work)]
    def export(label, flags):
        folder = tmp_path / label
        args = ai.build_parser().parse_args([*common_flags, "--out-dir", str(folder), *flags])
        ai.cmd_export_adjudication_batches(args)
        return {json.loads(line)["signature_hash"] for file in folder.glob("*.jsonl") for line in file.read_text(encoding="utf8").splitlines()}
    expected = set(names) - {"stable", "metadata", "decided", "held"}
    assert export("changed", incremental) == expected
    assert export("backlog", []) == expected | {"stable", "metadata"}
    assert export("threshold", [*incremental, "--min-total-amount", "150"]) == {"total"}
    capsys.readouterr()
    args = ai.build_parser().parse_args([*common_flags, *incremental, "--estimate-thresholds", "100", "150"])
    ai.cmd_export_adjudication_batches(args)
    assert [row["eligible_signatures"] for row in json.loads(capsys.readouterr().out)["thresholds"]] == [len(expected), 1]
    assert [p.read_bytes() for p in (prior, prior_work)] == stamp
    assert export("repeat", ["--changed-since", str(main), str(work)]) == set()
    missing = tmp_path / "missing.db"
    with pytest.raises((FileNotFoundError, RuntimeError)):
        export("changed", ["--changed-since", str(prior), str(missing), "--overwrite"])
    assert not missing.exists() and any((tmp_path / "changed").glob("*.jsonl"))
    incomplete = tmp_path / "incomplete-work.db"
    clone_fixture(prior_work, incomplete)
    with closing(sqlite3.connect(incomplete)) as conn:
        conn.execute(f"ALTER TABLE {ai.CAND_BASE} RENAME COLUMN candidate_reason TO legacy_reason")
    existing_packets = {p: p.read_bytes() for p in (tmp_path / "changed").iterdir()}
    with pytest.raises(sqlite3.OperationalError, match="candidate_reason"):
        export("changed", ["--changed-since", str(prior), str(incomplete), "--overwrite"])
    assert {p: p.read_bytes() for p in (tmp_path / "changed").iterdir()} == existing_packets


def test_balanced_refuses_identity_change_after_fast(tmp_path):
    target = workspace(tmp_path / "stage")
    generate(target, "fast", "--stable-order")
    with closing(sqlite3.connect(target[1])) as conn:
        conn.execute("UPDATE org_identity_token SET state='WA' WHERE state='OR'")
        conn.commit()
    with pytest.raises(RuntimeError, match="identity_sha256"):
        generate(target, "balanced", "--stable-order")


def test_staged_reviews_retain_provenance_and_park_changed_evidence(tmp_path):
    prior = workspace(tmp_path / "old")
    target = workspace(tmp_path / "stage", updated=True)
    for mode in ("fast","balanced"):
        generate(prior, mode, "--stable-order")
    ai.configure_grant_work_sidecar(*map(str, prior))
    with closing(ai.connect(str(prior[0]))) as conn:
        ai.create_decision_schema(conn)
        payload = {"decision": "SELECT_CANDIDATE", "candidate_id": "C1", "confidence": 1,
                   "confidence_label": "high", "reason_codes": ["fixture"], "explanation": "Reviewed.",
                   "needs_human_review": False}
        for key in ("unchanged","ambiguous","removed"):
            sig = conn.execute(f"SELECT * FROM {ai.SIG_TABLE} WHERE signature_hash=?", (key,)).fetchone()
            candidates = ai.candidates_for_signature(conn, key, 20)
            input_obj = ai.build_ai_input(sig, candidates)
            args = ai.build_parser().parse_args(["adjudicate", "--model", "reviewed-fixture"])
            args.temperature, args.top_p = 0, 0.9
            row = ai.decision_row_tuple(key, input_obj, candidates, payload, ai.validate_ai_output(payload, candidates, sig, 0), args)
            ai.insert_decision(conn, row)
        conn.commit()
    clone_fixture(prior[0], target[0])
    with closing(sqlite3.connect(target[0])) as conn:
        conn.execute("CREATE TABLE grant_recipient_resolved(grant_id INTEGER PRIMARY KEY)")
        conn.executemany("INSERT INTO grant_recipient_resolved VALUES(?)", [(i,) for i in range(1,10)])
        conn.commit()
    for mode in ("fast","balanced"):
        generate(target, mode, "--reuse-work-db", prior[1])
    source_bytes = hashlib.sha256(prior[0].read_bytes()).digest()
    flags = ["migrate-reviewed-decisions", "--staged-update", "--source-db", str(prior[0]),
             "--db", str(target[0]), "--work-db", str(target[1])]
    def run(label, *extra):
        return ai.main(flags + ["--audit-csv", str(tmp_path / (label+".csv")),
                                "--quarantine-jsonl", str(tmp_path / (label+".jsonl")), *extra])
    assert run("preview") == 0
    with closing(sqlite3.connect(target[0])) as conn:
        assert conn.execute("SELECT count(*) FROM grant_recipient_ai_decision").fetchone() == (3,)
        conn.execute("UPDATE grant_recipient_ai_decision SET explanation='independent edit' WHERE signature_hash='removed'")
        conn.commit()
    assert run("conflict", "--apply") == 1
    with closing(sqlite3.connect(target[0])) as conn:
        conn.execute("UPDATE grant_recipient_ai_decision SET explanation='Reviewed.' WHERE signature_hash='removed'")
        conn.commit()
    assert run("release", "--apply") == 0
    held = [json.loads(line) for line in (tmp_path / "release.jsonl").read_text().splitlines()]
    assert {r["signature_hash"] for r in held} == {"ambiguous", "removed"}
    assert all(r["source_decision"]["input_json"] for r in held)
    with closing(sqlite3.connect(target[0])) as conn:
        stored = dict(conn.execute(f"SELECT decision_sha256,decision_json FROM {evidence.QUARANTINED}"))
        assert {evidence.digest(r["source_decision"]):r["source_decision"] for r in held} == {
            sha:json.loads(original) for sha,original in stored.items()}
    stable = "SELECT signature_hash,model,prompt_hash,input_json,output_json,created_at,auto_accept FROM grant_recipient_ai_decision"
    with closing(sqlite3.connect(prior[0])) as src, closing(sqlite3.connect(target[0])) as dest:
        assert dest.execute(stable).fetchall() == src.execute(stable + " WHERE signature_hash='unchanged'").fetchall()
    assert hashlib.sha256(prior[0].read_bytes()).digest() == source_bytes

    # The candidate that displaced the original selection leaves in a later release.
    returned = workspace(tmp_path / "returned")
    clone_fixture(target[0], returned[0])
    for mode in ("fast", "balanced"):
        generate(returned, mode, "--stable-order")
    flags = ["migrate-reviewed-decisions", "--staged-update", "--source-db", str(target[0]),
             "--db", str(returned[0]), "--work-db", str(returned[1])]
    def review_again(label, *extra):
        assert run(label, *extra) == 0
        with (tmp_path / (label + ".csv")).open(encoding="utf-8-sig") as stream:
            return {r["signature_hash"]: r for r in csv.DictReader(stream)}

    ready = review_again("returned-preview")
    assert ready["ambiguous"]["decision_origin"] == "archived_original"
    assert ready["ambiguous"]["status"] == "eligible"
    with closing(sqlite3.connect(returned[1])) as conn:
        conn.execute("UPDATE grant_recipient_signature SET sample_purpose='different evidence' WHERE signature_hash='ambiguous'")
        conn.commit()
    assert "ambiguous" not in review_again("different-evidence")
    with closing(sqlite3.connect(returned[1])) as conn:
        conn.execute("UPDATE grant_recipient_signature SET sample_purpose='' WHERE signature_hash='ambiguous'")
        conn.commit()
    with closing(sqlite3.connect(returned[0])) as conn:
        evidence.create_table(conn, evidence.EXCLUSIONS)
        conn.execute(f"INSERT INTO {evidence.EXCLUSIONS} VALUES ('ambiguous','111111111','source conflict','{{}}')")
        conn.commit()
    assert "ambiguous" not in review_again("filed-hold")
    with closing(sqlite3.connect(returned[0])) as conn:
        conn.execute(f"DELETE FROM {evidence.EXCLUSIONS}")
        conn.commit()
    assert review_again("returned-release", "--apply")["ambiguous"]["status"] == "eligible"
    with closing(sqlite3.connect(prior[0])) as src, closing(sqlite3.connect(returned[0])) as dest:
        query = stable + " WHERE signature_hash='ambiguous'"
        assert dest.execute(query).fetchone() == src.execute(query).fetchone()
        assert dest.execute(f"SELECT count(*) FROM {evidence.QUARANTINED}").fetchone()[0] == len(held)


def test_archived_replay_requires_one_original_without_a_newer_decision_or_hold():
    with closing(sqlite3.connect(":memory:")) as c:
        c.execute("CREATE TABLE decisions(signature_hash TEXT PRIMARY KEY)")
        for table in (evidence.QUARANTINED, evidence.WAITING, evidence.EXCLUSIONS):
            evidence.create_table(c, table)
        for key in ("ready", "two_originals", "superseded", "held", "legacy_alias", "missing_output", "changed_example"):
            original = dict(signature_hash=key, candidate_set_hash="candidate-hash", selected_candidate_id="C1",
                            decision="SELECT_CANDIDATE", output_json='{"decision":"SELECT_CANDIDATE"}')
            packet = {"grant_recipient_signature":{"signature_hash":key}, "candidates":[
                {"candidate_id":"C1", "source":"returns_dba_name" if key == "legacy_alias" else "bmf_name"}]}
            if key == "missing_output":
                original["output_json"] = None
            evidence.archive_original(c, original)
            reasons = ["review_evidence_changed_or_incomplete"]
            if key != "changed_example":
                reasons.append("candidate_set_changed")
            evidence.remember_changed_candidates(c, original, reasons, packet)
            if key == "two_originals":
                evidence.archive_original(c, {**original, "selected_candidate_id":"C2"})
        c.execute("INSERT INTO decisions VALUES ('superseded')")
        c.execute(f"INSERT INTO {evidence.EXCLUSIONS} VALUES ('held','111111111','different entity','{{}}')")
        assert [r[0] for r in evidence.waiting_reviews(c, "decisions")] == ["ready"]


def test_late_worker_decision_must_match_current_packet(tmp_path):
    main, work = workspace(tmp_path / "stage")
    generate((main, work), "fast")
    with closing(ai.connect(str(main))) as conn:
        sig = conn.execute(f"SELECT * FROM {ai.SIG_TABLE} WHERE signature_hash='unchanged'").fetchone()
        packet = ai.build_ai_input(sig, ai.candidates_for_signature(conn, "unchanged", 20))
    decisions, audit = tmp_path / "worker.jsonl", tmp_path / "audit.csv"
    record = {"signature_hash": "unchanged", "input_sha256": worker.packet_input_sha256(packet),
              "output": {"decision": "SELECT_CANDIDATE", "candidate_id": "C1", "confidence": 1,
                         "confidence_label": "high", "reason_codes": [], "explanation": "Exact name.",
                         "needs_human_review": False}}
    flags = ["import-adjudication-decisions", "--db", str(main), "--work-db", str(work), "--in-file",
             str(decisions), "--audit-csv", str(audit), "--require-input-fingerprint", "--regenerate"]
    decisions.write_text(json.dumps(record), encoding="utf-8")
    assert ai.main(flags) == 0
    with closing(sqlite3.connect(main)) as conn:
        original = conn.execute("SELECT * FROM grant_recipient_ai_decision").fetchall()
        assert len(original) == 1
    with closing(sqlite3.connect(work)) as conn:
        conn.execute("UPDATE grant_recipient_ai_candidate SET ein='987654321' WHERE signature_hash='unchanged' AND candidate_id='C1'")
        conn.commit()
    for reason in ("packet_input_changed", "missing_packet_fingerprint"):
        assert ai.main(flags) == 0
        with audit.open(encoding="utf-8-sig") as fh:
            assert next(csv.DictReader(fh))["validation_error"] == reason
        with closing(sqlite3.connect(main)) as conn:
            assert conn.execute("SELECT * FROM grant_recipient_ai_decision").fetchall() == original
        record.pop("input_sha256", None)
        decisions.write_text(json.dumps(record), encoding="utf-8")


def test_optional_ai_threshold_and_retry(tmp_path, monkeypatch):
    main, work = workspace(tmp_path / "stage")
    generate((main, work), "fast")
    with closing(sqlite3.connect(work)) as conn:
        conn.execute("UPDATE grant_recipient_signature SET total_amount=1000, grant_count=2 WHERE signature_hash='unchanged'")
        conn.commit()
    with closing(sqlite3.connect(main)) as conn:
        ai.create_decision_schema(conn)
    common = ["--db", str(main), "--work-db", str(work)]
    packets, decisions = tmp_path / "packets", tmp_path / "decisions"
    assert ai.main(["export-adjudication-batches", *common, "--min-total-amount", "1000", "--out-dir", str(packets)]) == 0
    calls = []
    def model(packet, args):
        calls.append(packet["signature_hash"])
        if len(calls) == 1:
            raise TimeoutError("fixture model unavailable")
        return {"decision": "SELECT_CANDIDATE", "candidate_id": "C1", "confidence": 1,
                "confidence_label": "high", "reason_codes": [], "explanation": "Reviewed.",
                "needs_human_review": False}, 0
    monkeypatch.setattr(worker, "call_with_candidate_id_retries", model)
    flags = ["--input-dir", str(packets), "--output-dir", str(decisions), "--stop-on-error", "--error-retries", "0"]
    with pytest.raises(RuntimeError, match="Adjudication failed"):
        worker.main(flags)
    with closing(sqlite3.connect(main)) as conn:
        assert not conn.execute("SELECT 1 FROM grant_recipient_ai_decision").fetchone()
    assert worker.main(flags) == worker.main(flags) == 0
    assert ai.main(["import-adjudication-decision-dir", *common, "--in-dir", str(decisions),
                    "--audit-dir", str(tmp_path / "audits"), "--require-input-fingerprint", "--fail-on-invalid"]) == 0
    assert calls == ["unchanged", "unchanged"]
    with closing(sqlite3.connect(main)) as conn:
        assert conn.execute("SELECT signature_hash,selected_candidate_id FROM grant_recipient_ai_decision").fetchall() == [("unchanged", "C1")]


def test_archive_reconciliation_separates_changed_evidence_from_unverified_repeats(tmp_path):
    main, work = workspace(tmp_path / "stage")
    for mode in ("fast", "balanced"):
        generate((main, work), mode)
    archive = tmp_path / "imports" / "ai_decisions_fixture"
    archive.mkdir(parents=True)
    reviewed = ["unchanged", "ambiguous", "token_keep", "removed", "old_empty", "absent", "unchanged"]
    records = [{"signature_hash": key, "output": {"decision": "NO_MATCH" if n else "HUMAN_REVIEW"}}
               for n, key in enumerate(reviewed)]
    (archive / "decisions_000001.jsonl").write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    with closing(ai.connect(str(main))) as conn:
        ai.create_decision_schema(conn)
        conn.execute("INSERT INTO grant_recipient_ai_decision(signature_hash, model) VALUES ('removed','rule:fixture')")
        conn.commit()
        same = ai.candidate_set_fingerprint(ai.candidates_for_signature(conn, "unchanged", 20))
    previous = tmp_path / "previous.csv"
    with previous.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(("signature_hash","source_candidate_set_hash","derived_source_candidate_set_hash","status","reasons"))
        writer.writerow(("unchanged",same,same,"quarantined","candidate_set_changed"))
        writer.writerow(("ambiguous","different","different","quarantined","candidate_set_changed"))
    report = tmp_path / "archive.csv"
    result = archive_audit.audit(main, work, archive.parent, review_audit=previous, csv_path=report, min_total_amount=100)
    assert result["distinct_signatures"] == 6 and result["records"] == 7 and result["multiple_outputs"] == 1
    assert result["changed_candidates_requeue"] == result["changed_candidates_at_or_above_minimum"] == 1
    assert result["held_for_archive_review"] == 2
    with report.open(encoding="utf-8-sig") as f:
        items = {r["signature_hash"]: r for r in csv.DictReader(f)}
    assert items["unchanged"]["archive_disposition"] == "original_candidate_set_returned"
    assert items["token_keep"]["hold_for_archive_review"] == "1"
    assert items["ambiguous"]["hold_for_archive_review"] == "0"
    flags = ["export-adjudication-batches","--db",str(main),"--work-db",str(work),
             "--out-dir",str(tmp_path / "export"),"--review-holds-csv",str(report)]
    assert ai.main(flags) == 0
    packets = (tmp_path / "export" / "adjudication_packets_000001.jsonl").read_text(encoding="utf-8").splitlines()
    exported = {json.loads(p)["signature_hash"] for p in packets}
    assert "ambiguous" in exported and not {"unchanged", "token_keep", "removed"}.intersection(exported)


def clone_fixture(source, destination):
    with closing(sqlite3.connect(source)) as old, closing(sqlite3.connect(destination)) as new:
        old.backup(new)


def test_original_grant_proof_survives_sample_change_and_rejects_replacement(tmp_path, monkeypatch):
    old, target = workspace(tmp_path / "old"), workspace(tmp_path / "stage")
    key = "unchanged"
    for pair in (old, target):
        for mode in ("fast", "balanced"):
            generate(pair, mode, "--stable-order")
    ai.configure_grant_work_sidecar(*map(str, old))
    with closing(ai.connect(str(old[0]))) as c:
        loader.build_schema(c)
        example_xml = tmp_path / "filing.xml"
        original_bytes = b"<Return><Grant>Scholarships</Grant></Return>"
        example_xml.write_bytes(original_bytes)
        c.execute("INSERT INTO returns (filing_id,ein,org_name,source_file) VALUES ('filing','123456780','Example Funder',?)", (str(example_xml),))
        c.execute("""INSERT INTO grants (id,filing_id,business_name_line1_txt,us_city_nm,us_state_abbreviation_cd,
                     us_zip_cd,cash_grant_amt,purpose_of_grant_txt) VALUES (1,'filing','Fixed Entity','Salem','OR','97301',75,'Scholarships')""")
        c.execute(f"UPDATE {ai.SIG_TABLE} SET sample_purpose='Scholarships',sample_grantor_ein='123456780',"
                  "sample_grantor_name='Example Funder' WHERE signature_hash=?", (key,))
        ai.create_decision_schema(c)
        sig = c.execute(f"SELECT * FROM {ai.SIG_TABLE} WHERE signature_hash=?", (key,)).fetchone()
        candidates = ai.candidates_for_signature(c, key, 20)
        packet = ai.build_ai_input(sig, candidates)
        output = {"decision": "SELECT_CANDIDATE", "candidate_id": "C1", "confidence": 1,
                  "confidence_label": "high", "reason_codes": [], "explanation": "Reviewed.", "needs_human_review": False}
        row = ai.decision_row_tuple(key, packet, candidates, output, ai.validate_ai_output(output, candidates, sig, 0),
                                    SimpleNamespace(model="fixture-review"))
        ai.insert_decision(c, row)
        decision = c.execute(f"SELECT * FROM {ai.DECISION_TABLE}").fetchone()
        raw = c.execute(evidence.RAW_QUERY, (1,)).fetchone()
        evidence.create_table(c, evidence.PROOFS)
        c.execute(f"INSERT INTO {evidence.PROOFS} VALUES (?,?,?,?,?,?,?,?,?,?)", (
            key, ai.reviewed_decision_digest(decision), 1, "filing", evidence.raw_digest(raw), hashlib.sha256(original_bytes).hexdigest(), 1,
            evidence.packet_digest(ai._review_evidence(packet)), "123456780", json.dumps(evidence.dependencies(c, key))))
        proof = c.execute(f"SELECT * FROM {evidence.PROOFS}").fetchone()
        original = ai._review_evidence(packet)
        assert evidence.verify_example(c, proof, original, original, decision["selected_ein"])
        example_xml.write_bytes(b"<Return><Grant>Corrected recipient</Grant></Return>")
        assert not evidence.verify_example(c, proof, original, original, decision["selected_ein"])
        example_xml.unlink()
        assert not evidence.verify_example(c, proof, original, original, decision["selected_ein"])
        example_xml.write_bytes(original_bytes)
        # A donor and purpose observed on separate rows do not prove the original example.
        moved = dict(proof)
        moved["dependencies_json"] = json.dumps(evidence.dependencies(c, key, xml_paths={"filing":"filing.xml"}))
        monkeypatch.setenv("IRS_XML_ROOT", str(tmp_path))
        c.execute("UPDATE returns SET source_file=? WHERE filing_id='filing'", (str(tmp_path / "old_root" / "filing.xml"),))
        assert evidence.verify_example(c, moved, original, original, decision["selected_ein"])
        c.execute("UPDATE returns SET source_file=? WHERE filing_id='filing'", (str(tmp_path / "old_root" / "other.xml"),))
        assert not evidence.verify_example(c, moved, original, original, decision["selected_ein"])
        c.execute("UPDATE returns SET source_file=? WHERE filing_id='filing'", (str(example_xml),))
        mixed = json.loads(json.dumps(original))
        mixed["grant_recipient_signature"]["sample_purpose"] = "A different award"
        assert not evidence.verify_example(c, proof, mixed, original, decision["selected_ein"])
        changed = json.loads(json.dumps(original))
        changed["candidates"][0]["street"] = "Another address"
        assert not evidence.verify_example(c, proof, original, changed, decision["selected_ein"])
        changed = json.loads(json.dumps(original))
        changed["grant_recipient_signature"]["sample_grantor_ein"] = decision["selected_ein"]
        assert not evidence.verify_example(c, proof, original, changed, decision["selected_ein"])
        supported = dict(proof)
        supported["dependencies_json"] = json.dumps(evidence.dependencies(c, key, eins=[decision["selected_ein"]], grants=[1], members=True))
        assert evidence.verify_example(c, supported, original, original, decision["selected_ein"])
        c.execute("SAVEPOINT evidence_test")
        c.execute(f"UPDATE {ai.ORG_IDENTITY_TABLE} SET legal_name='Changed filing' WHERE ein=?", (decision["selected_ein"],))
        assert not evidence.verify_example(c, supported, original, original, decision["selected_ein"])
        c.execute("ROLLBACK TO evidence_test")
        c.execute(f"UPDATE {ai.SIG_GRANT_TABLE} SET signature_hash='another' WHERE grant_id=1")
        assert not evidence.verify_example(c, proof, original, original, decision["selected_ein"])
        c.execute("ROLLBACK TO evidence_test")
        c.execute("RELEASE evidence_test")
        c.commit()
    clone_fixture(old[0], target[0])
    with closing(sqlite3.connect(target[0])) as c:
        c.execute(f"DROP TABLE {evidence.PROOFS}")
        c.execute("CREATE TABLE grant_recipient_resolved(grant_id INTEGER PRIMARY KEY)")
        c.executemany("INSERT INTO grant_recipient_resolved VALUES (?)", [(i,) for i in range(1,9)])
        c.commit()
    with closing(sqlite3.connect(target[1])) as c:
        c.execute("UPDATE grant_recipient_signature SET sample_purpose='Changed sample',sample_grantor_name='Another donor' "
                  "WHERE signature_hash=?", (key,))
        c.commit()
    flags = ["migrate-reviewed-decisions", "--staged-update", "--source-db", str(old[0]), "--db", str(target[0]),
             "--work-db", str(target[1])]

    def run(label, *extra):
        path = tmp_path / f"{label}.csv"
        assert ai.main([*flags, "--audit-csv", str(path), "--quarantine-jsonl", str(path.with_suffix(".jsonl")), *extra]) == 0
        with path.open(encoding="utf-8-sig") as f:
            return next(csv.DictReader(f))

    assert run("preview")["reasons"] == "original_filed_grant_verified"
    with closing(sqlite3.connect(target[0])) as c:
        assert not evidence.exists(c, evidence.PROOFS)
        c.execute("UPDATE grants SET cash_grant_amt=76 WHERE id=1")
        c.commit()
    assert run("changed")["reasons"] == "original_filed_grant_or_support_changed"
    with closing(sqlite3.connect(target[0])) as c:
        c.execute("UPDATE grants SET cash_grant_amt=75 WHERE id=1")
        c.commit()
    assert run("release", "--apply")["status"] == "eligible"
    with closing(sqlite3.connect(target[0])) as c:
        assert c.execute(f"SELECT count(*) FROM {evidence.PROOFS}").fetchone() == (1,)
        assert c.execute(f"SELECT input_json,output_json FROM {ai.DECISION_TABLE}").fetchone() == (
            decision["input_json"],decision["output_json"])


def test_recipient_exclusion_blocks_only_the_filed_pair_and_keeps_history(tmp_path):
    pair = workspace(tmp_path / "stage")
    for mode in ("fast", "balanced"):
        generate(pair, mode, "--stable-order")
    with closing(ai.connect(str(pair[0]))) as c:
        ai.create_decision_schema(c)
        key = "unchanged"
        sig = c.execute(f"SELECT * FROM {ai.SIG_TABLE} WHERE signature_hash=?", (key,)).fetchone()
        candidates = ai.candidates_for_signature(c, key, 20)
        payload = {"decision":"SELECT_CANDIDATE", "candidate_id":"C1", "confidence":1, "confidence_label":"high",
                   "reason_codes":[], "explanation":"Old rule.", "needs_human_review":False}
        prior = ai.decision_row_tuple(key, ai.build_ai_input(sig, candidates), candidates, payload,
            ai.validate_ai_output(payload,candidates,sig,0), SimpleNamespace(model="rule:fixture"))
        ai.insert_decision(c, prior)
        evidence.create_table(c, evidence.EXCLUSIONS)
        ein = candidates[0]["ein"]
        c.execute(f"INSERT INTO {evidence.EXCLUSIONS} VALUES (?,?,?,?)", (key, candidates[1]["ein"], "Other entity.", "{}"))
        c.commit()
        ai._hold_excluded_selections(c)
        assert c.execute(f"SELECT selected_ein FROM {ai.DECISION_TABLE}").fetchone()[0] == ein
        c.execute(f"INSERT INTO {evidence.EXCLUSIONS} VALUES (?,?,?,?)", (key, ein, "Filed name identifies a different entity.", "{}"))
        c.commit()
        ai._hold_excluded_selections(c)
        ai._hold_excluded_selections(c)
        held = c.execute(f"SELECT * FROM {ai.DECISION_TABLE}").fetchone()
        assert (held["decision"],held["auto_accept"],held["selected_ein"]) == ("HUMAN_REVIEW",0,"")
        assert held["candidate_set_hash"] == ai.candidate_set_fingerprint(candidates)
        archived = c.execute(f"SELECT decision_json FROM {evidence.HISTORY}").fetchall()
        assert len(archived) == 1 and json.loads(archived[0][0])["selected_ein"] == ein
        c.execute("CREATE TABLE visible(grant_id INTEGER PRIMARY KEY, resolved_ein TEXT, final_resolved_ein TEXT)")
        c.execute("INSERT INTO visible VALUES(1,'',?)", (ein,))
        with pytest.raises(ValueError, match="excludes EIN"):
            evidence.check_visible_exclusions(c, "visible", lambda _: key)
        # A stronger first pass can move this row out of the second-pass work table.
        c.execute(f"DELETE FROM {ai.SIG_GRANT_TABLE} WHERE grant_id=1")
        loader.build_schema(c)
        c.execute("INSERT INTO returns(filing_id) VALUES('example')")
        c.execute("INSERT INTO grants(id,filing_id,business_name_line1_txt) VALUES(1,'example','Fixed Entity')")
        c.execute("UPDATE visible SET resolved_ein=?", (ein,))
        with pytest.raises(ValueError, match="first-pass"):
            evidence.check_visible_exclusions(c, "visible", lambda _: key)
        evidence.check_visible_exclusions(c, "visible", lambda _: "legitimate-other-recipient")


def raw_main(path):
    with closing(sqlite3.connect(path)) as conn:
        loader.build_schema(conn)
        conn.executemany("INSERT INTO returns (filing_id,ein,tax_year,return_type,org_name) VALUES (?,?,2024,'990',?)",
                         [("grantor", "999999999", "Award Maker"), ("one", "111111111", "Original Recipient")])
        conn.executemany("INSERT INTO grants (id,filing_id,business_name_line1_txt,cash_grant_amt) VALUES (?,?,?,?)",
                         [(1, "grantor", "Original Recipient", 200), (2, "grantor", "Copper Path", 30),
                          (3, "one", "Unchanged Example", 100), (4, "one", "Removed Grant", 5)])
        loader.rebuild_canonical(conn)
        loader.build_views_indexes(conn)
        ai.create_decision_schema(conn)
        conn.commit()


def test_filed_second_name_line_and_explicit_alias_survive_import_and_legacy_checkpoint(tmp_path):
    folder = tmp_path / "xml"
    folder.mkdir()
    inputs = [
        ("owner", "123456780", "Retirees of the Inter-", "American Bank", ""),
        ("real_alias", "987654320", "North Regional", "Charitable Foundation",
         "<DoingBusinessAsNm><BusinessNameLine1Txt>Real</BusinessNameLine1Txt><BusinessNameLine2Txt>Alias</BusinessNameLine2Txt></DoingBusinessAsNm>"),
    ]
    for filing, ein, first, second, dba in inputs:
        (folder / (filing + ".xml")).write_text(f"""<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd>
            <TaxYr>2024</TaxYr><Filer><EIN>{ein}</EIN><BusinessName><BusinessNameLine1Txt>{first}</BusinessNameLine1Txt>
            <BusinessNameLine2Txt>{second}</BusinessNameLine2Txt></BusinessName>{dba}</Filer></ReturnHeader></Return>""")
    prior, target, reference = [tmp_path / name for name in ("old.db", "target.db", "reference.db")]
    raw_main(prior)
    with closing(sqlite3.connect(prior)) as c:
        c.row_factory = sqlite3.Row
        loader.load_data(c, [folder], workers=1, chunksize=1, commit_every=1)
        actual = {r["filing_id"]:(r["legal_name"],r["dba_name"]) for r in c.execute(f"SELECT * FROM {grant_filer_names.TABLE}")}
        assert actual == {"owner":("Retirees of the Inter-American Bank",""),
                          "real_alias":("North Regional Charitable Foundation","Real Alias")}
        c.execute("INSERT INTO grants (id,filing_id,business_name_line1_txt) VALUES (20,'grantor','American Bank')")
        c.execute("INSERT INTO grants (id,filing_id,business_name_line1_txt) VALUES (21,'grantor','Real Alias')")
        c.execute(f"DROP TABLE {grant_filer_names.TABLE}")
        loader.rebuild_canonical(c)
    resolver.main(["--db", str(prior), "--full-refresh", "--track-updates"])
    with closing(sqlite3.connect(prior)) as c:
        version, thresholds = json.loads(c.execute(f"SELECT policy FROM {grant_resolver_updates.TABLE}").fetchone()[0])
        # Construct the authentic v1 certificate, including its historical identity and grant column layouts.
        ids = grant_resolver_updates.identities_sql(c, legacy_names=True, with_facts=False)
        c.execute(f"UPDATE {grant_resolver_updates.TABLE} SET policy=?,identities=?,grants=?",
                  (json.dumps(["nonfuzzy_v1",thresholds]), grant_resolver_updates.fingerprint(c, ids),
                   grant_resolver_updates.fingerprint(c, grant_resolver_updates.grant_inputs(c, with_facts=False))))
        assert c.execute("SELECT resolved_ein FROM grant_recipient_resolved WHERE grant_id=20").fetchone()[0] == "123456780"
        # A certified stage may learn additional filed names after its original resolver pass.
        grant_filer_names.create_schema(c)
        for p in folder.glob("*.xml"):
            grant_filer_names.store(c, loader.extract_file(str(p))["header"])
        c.commit()
    clone_fixture(prior, target)
    clone_fixture(prior, reference)
    resolver.main(["--db", str(target), "--update-from", str(prior)])
    resolver.main(["--db", str(reference), "--full-refresh"])
    with closing(sqlite3.connect(target)) as c, closing(sqlite3.connect(reference)) as full:
        q = "SELECT grant_id,resolved_ein FROM grant_recipient_resolved ORDER BY grant_id"
        assert c.execute(q).fetchall() == full.execute(q).fetchall()
        matched = dict(c.execute(q))
        assert not matched[20] and matched[21] == "987654320"
    ai.configure_grant_work_sidecar(str(target), str(tmp_path / "names-work.db"))
    with closing(ai.connect(str(target))) as c:
        ai.create_identity_schema(c, create_fts=False)
        ai.import_returns_identity(c, 100, False)
        names = {(r["source"],r["display_name"]) for r in c.execute(f"SELECT * FROM {ai.ORG_IDENTITY_TABLE}")}
        assert ("returns_org_name","Retirees of the Inter-American Bank") in names
        assert ("returns_dba_name","American Bank") not in names
        assert ("returns_dba_name","Real Alias") in names


def test_first_pass_ein_hold_survives_retries_and_reopens_after_withdrawal(tmp_path):
    old, held, reopened = [tmp_path / name for name in ("prior.db", "held.db", "reopened.db")]
    raw_main(old)
    with closing(sqlite3.connect(old)) as c:
        c.execute("INSERT INTO grants(id,filing_id,business_name_line1_txt,us_state_abbreviation_cd) VALUES(5,'grantor','Original Recipient','OR')")
        c.commit()
    resolver.main(["--db", str(old), "--full-refresh", "--track-updates"])
    clone_fixture(old, held)
    with closing(sqlite3.connect(held)) as c:
        c.row_factory = sqlite3.Row
        key = ai.reported_grant_signature(evidence.displayed_example(c.execute(evidence.RAW_QUERY, (1,)).fetchone()))
        evidence.create_table(c, evidence.EXCLUSIONS)
        c.execute(f"INSERT INTO {evidence.EXCLUSIONS} VALUES (?,?,?,?)", (key, "111111111", "Filed payee differs", "{}"))
        c.commit()
    run = ["--db", str(held), "--update-from", str(old)]
    resolver.main(run)
    resolver.main(run)
    with closing(sqlite3.connect(held)) as c:
        assert c.execute("SELECT resolved_ein,match_method FROM grant_recipient_resolved WHERE grant_id=1").fetchone() == ("", "filed_recipient_hold")
        assert c.execute("SELECT resolved_ein FROM grant_recipient_resolved WHERE grant_id=5").fetchone() == ("111111111",)
        [(gid, sha, record)] = c.execute(f"SELECT grant_id,resolution_sha256,resolution_json FROM {evidence.FIRST_PASS_HISTORY}")
        assert gid == 1 and json.loads(record)["resolved_ein"] == "111111111"
        assert evidence.digest(json.loads(record)) == sha
    clone_fixture(held, reopened)
    with closing(sqlite3.connect(reopened)) as c:
        c.execute(f"DELETE FROM {evidence.EXCLUSIONS}")
        c.commit()
    # A different input ledger invalidates the already-completed retry path.
    with pytest.raises(ValueError, match="differ from the prior certified output"):
        resolver.main(["--db", str(reopened), "--update-from", str(old)])
    resolver.main(["--db", str(reopened), "--update-from", str(held)])
    with closing(sqlite3.connect(reopened)) as c:
        assert c.execute("SELECT resolved_ein FROM grant_recipient_resolved WHERE grant_id=1").fetchone() == ("111111111",)


def test_filed_payee_hold_blocks_an_organization_at_the_same_address(tmp_path):
    old, target, full, later = [tmp_path / n for n in ("old.db", "target.db", "full.db", "later.db")]
    raw_main(old)
    with closing(sqlite3.connect(old)) as c:
        c.execute("UPDATE returns SET us_address_line1='1 Sea Rd', city='SALEM',state='OR',zip='97301' WHERE filing_id='one'")
        c.execute("""INSERT INTO grants(id,filing_id,us_address_line1_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt)
                     VALUES(5,'grantor','1 Sea Rd','SALEM','OR','97301',100)""")
        assert grant_resolver_updates.exclusion_fingerprint(c) == evidence.digest([])
        c.commit()
    resolver.main(["--db", str(old), "--full-refresh", "--track-updates"])
    clone_fixture(old, target)
    folder = tmp_path / "xml"
    folder.mkdir()
    address = "<RecipientUSAddress><AddressLine1Txt>1 Sea Rd</AddressLine1Txt><CityNm>SALEM</CityNm><StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>97301</ZIPCd></RecipientUSAddress>"
    groups = "".join("<GrantOrContributionPdDurYrGrp>"+label+address+"<Amt>500</Amt></GrantOrContributionPdDurYrGrp>" for label in (
        "<RecipientPersonNm>Filed Person</RecipientPersonNm>", "", "<RecipientBusinessName><BusinessNameLine1Txt>Original Recipient</BusinessNameLine1Txt></RecipientBusinessName>"))
    (folder / "new.xml").write_text("<Return><ReturnHeader><ReturnTypeCd>990PF</ReturnTypeCd><TaxYr>2025</TaxYr><Filer><EIN>999999999</EIN><BusinessName><BusinessNameLine1Txt>Maker</BusinessNameLine1Txt></BusinessName></Filer></ReturnHeader><ReturnData><IRS990PF>"+groups+"</IRS990PF></ReturnData></Return>")
    with closing(sqlite3.connect(target)) as c:
        loader.load_data(c, [folder], workers=1, chunksize=1, commit_every=1)
        loader.rebuild_canonical(c)
        c.commit()
    clone_fixture(target, full)
    resolver.main(["--db", str(target), "--update-from", str(old)])
    resolver.main(["--db", str(target), "--update-from", str(old)])
    resolver.main(["--db", str(full), "--full-refresh", "--track-updates"])
    for path in (target, full):
        with closing(sqlite3.connect(path)) as c:
            c.row_factory = sqlite3.Row
            values = [tuple(row) for row in c.execute("SELECT grant_id,resolved_ein,match_status,match_method FROM grant_recipient_resolved WHERE grant_id>=5 ORDER BY grant_id")]
            assert values[0][1] == values[3][1] == "111111111"
            assert values[1][1:] == ("", "filed_payee_review", "filed_person_name_only")
            assert values[2][1:] == ("", "filed_payee_review", "filed_payee_unidentified")
            options = ai.build_parser().parse_args(["build-signatures"])
            assert {row["grant_id"] for row in ai.iter_signature_source_rows(c, options)}.isdisjoint({6,7})
            ai._create_applied_table(c, ai.APPLIED_TABLE)
            c.execute(f"INSERT INTO {ai.APPLIED_TABLE} VALUES (6,'stale','111111111','Wrong',1,'SELECT','fixture','today')")
            ai._create_final_view(c)
            assert not c.execute(f"SELECT final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=6").fetchone()[0]
            with pytest.raises(ValueError, match="Filed payee"):
                ai._check_filed_grant_exclusions(c)
            c.rollback()
    clone_fixture(target, later)
    with closing(sqlite3.connect(later)) as c:
        c.execute("UPDATE grants SET filed_payee_source=NULL,recipient_person_nm=NULL,filed_payee_group=NULL,filed_payee_ordinal=NULL WHERE id=6")
        c.commit()
    resolver.main(["--db", str(later), "--update-from", str(target)])
    with closing(sqlite3.connect(later)) as c:
        assert c.execute("SELECT resolved_ein FROM grant_recipient_resolved WHERE grant_id=6").fetchone() == ("111111111",)
        assert c.execute("SELECT resolved_ein FROM grant_recipient_resolved WHERE grant_id=7").fetchone() == ("",)


def test_selective_first_pass_matches_full_after_amendment_and_removal(tmp_path, monkeypatch):
    old, new, full = [tmp_path / name for name in ("prior.db", "stage.db", "reference.db")]
    raw_main(old)
    resolver.main(["--db", str(old), "--full-refresh", "--track-updates"])
    clone_fixture(old, new)
    with closing(sqlite3.connect(new)) as conn:
        conn.executemany("INSERT INTO returns (filing_id,ein,tax_year,return_type,org_name,dba_name) VALUES (?,?,2024,'990',?,?)",
                         [("z_amended", "999999999", "Award Maker", ""), ("two", "222222222", "Original Recipient", "Copper Path")])
        conn.execute("DELETE FROM grants WHERE id=4")
        conn.execute("INSERT INTO grants(id,filing_id,business_name_line1_txt) VALUES(5,'z_amended','Copper Path')")
        loader.rebuild_canonical(conn)
    clone_fixture(new, full)
    resolver.main(["--db", str(full), "--full-refresh"])
    scored = []
    original = resolver.resolve_one
    def record(row, *args, **kwargs):
        scored.append(row["grant_id"])
        return original(row, *args, **kwargs)
    monkeypatch.setattr(resolver, "resolve_one", record)
    resolver.main(["--db", str(new), "--update-from", str(old), "--batch-size", "1"])
    assert scored == [1, 2, 5]
    query = f"SELECT {','.join(resolver.FIELDNAMES[:-1])} FROM grant_recipient_resolved ORDER BY grant_id"
    with closing(sqlite3.connect(new)) as conn, closing(sqlite3.connect(full)) as ref:
        assert conn.execute(query).fetchall() == ref.execute(query).fetchall()
        assert conn.execute("SELECT tax_year FROM grant_recipient_resolved WHERE grant_id=1").fetchone() == (None,)
        assert conn.execute("SELECT resolved_ein FROM grant_recipient_resolved WHERE grant_id=2").fetchone() == ("222222222",)
    # A replaced prior input must fail even after a previously staged upsert.
    broken = tmp_path / "broken.db"
    clone_fixture(old, broken)
    with closing(sqlite3.connect(old)) as conn:
        conn.execute("UPDATE grants SET cash_grant_amt=999 WHERE id=1")
        conn.commit()
    with closing(sqlite3.connect(broken)) as conn:
        before = conn.execute(query).fetchall()
    with pytest.raises(ValueError, match="Prior grants have changed"):
        resolver.main(["--db", str(broken), "--update-from", str(old), "--batch-size", "1"])
    with closing(sqlite3.connect(broken)) as conn:
        assert conn.execute(query).fetchall() == before


def bmf_files(directory, entries):
    directory.mkdir()
    for ix in range(1, 5):
        with (directory / f"eo{ix}.csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(("EIN","NAME","SORT_NAME","STREET","CITY","STATE","ZIP","STATUS"))
            if ix == 1:
                writer.writerows(entries)


def test_impact_preview_xml_bmf_and_no_change(tmp_path):
    main, work = workspace(tmp_path / "pair")
    generate((main, work), "fast")
    generate((main, work), "balanced")
    old, new = tmp_path / "old_bmf", tmp_path / "new_bmf"
    present = ("123456789","Other Name","","","SALEM","OR","97301")
    bmf_files(old, [(*present, "active")])
    bmf_files(new, [(*present, "changed"), ("555555555","New Name","Periwinkle","","SALEM","OR","97301","active")])
    with closing(sqlite3.connect(main)) as conn:
        conn.row_factory = sqlite3.Row
        loader.build_schema(conn)
        ai.create_decision_schema(conn)
        conn.execute("ATTACH DATABASE ? AS work", (str(work),))
        conn.execute("INSERT INTO grant_recipient_ai_decision(signature_hash,model) VALUES ('old_empty','external:fixture')")
        bmf = planner.plan(conn, bmf_before=old, bmf_after=new)
        assert bmf["bmf_regions"]["eo1.csv"]["changed_matching_eins"] == 1
        assert bmf["historical_first_pass_grants_to_check"] == 0
        assert bmf["previously_empty_among_these"] == bmf["nonrule_decisions_among_these"] == 1
        assert planner.plan(conn, bmf_before=old, bmf_after=old)["existing_signatures_with_changed_identity_keys"] == 0
        xml = tmp_path / "xml"
        xml.mkdir()
        (xml / "123_public.xml").write_text(
            "<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2024</TaxYr><Filer><EIN>999999998</EIN>"
            "<BusinessName><BusinessNameLine1Txt>Fixed Entity</BusinessNameLine1Txt></BusinessName></Filer></ReturnHeader>"
            "<ReturnData><IRS990/><IRS990ScheduleI><RecipientTable><CashGrantAmt>75</CashGrantAmt></RecipientTable>"
            "</IRS990ScheduleI></ReturnData></Return>", encoding="utf-8")
        conn.execute("INSERT INTO grants(id,filing_id,business_name_line1_txt) VALUES(1,'other','Fixed Entity')")
        combined = planner.plan(conn, [xml], old, new)
        assert combined["new_grant_rows"] == combined["historical_first_pass_grants_to_check"] == 1
        assert combined["existing_signatures_with_changed_identity_keys"] > bmf["existing_signatures_with_changed_identity_keys"]


def test_preview_includes_historical_filed_names_until_each_pass_has_migrated():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        loader.build_schema(conn)
        grant_filer_names.create_schema(conn)
        conn.execute("ATTACH DATABASE ':memory:' AS work")
        conn.execute("CREATE TABLE work.org_identity(ein,filing_id,source,legal_name,alias_name)")
        conn.execute("""INSERT INTO returns(filing_id,ein,org_name,dba_name,city,state,zip)
            VALUES ('filing','555555555','North Bridge','Learning Center','Salem','OR','97301')""")
        conn.execute(f"INSERT INTO {grant_filer_names.TABLE} VALUES ('filing','555555555','North Bridge Learning Center','')")
        conn.executemany("INSERT INTO work.org_identity VALUES ('555555555','filing',?,?,?)", [
            ("returns_org_name", "North Bridge", ""), ("returns_dba_name", "North Bridge", "Learning Center")])
        opts = resolver.parse_args([])
        grant_resolver_updates.ensure_checkpoint_schema(conn)
        conn.execute(f"INSERT INTO {grant_resolver_updates.TABLE} VALUES (1,?,'','','','')",
                     (grant_resolver_updates.policy(opts, legacy_names=True),))
        first, candidates = reuse.LookupChanges(), reuse.LookupChanges()
        assert planner.historical_filed_name_changes(conn, first, candidates) == {
            "first_pass_filings": 1, "candidate_identity_filings": 1}
        assert first.names == {resolver.normalize_name(n) for n in ("North Bridge", "Learning Center", "North Bridge Learning Center")}
        assert candidates.names == {ai.normalize_name(n) for n in ("North Bridge", "Learning Center", "North Bridge Learning Center")}
        conn.execute(f"UPDATE {grant_resolver_updates.TABLE} SET policy=?", (grant_resolver_updates.policy(opts),))
        assert planner.historical_filed_name_changes(conn, reuse.LookupChanges(), reuse.LookupChanges()) == {
            "first_pass_filings": 0, "candidate_identity_filings": 1}
        conn.execute("DELETE FROM work.org_identity")
        conn.execute("INSERT INTO work.org_identity VALUES ('555555555','filing','returns_org_name','North Bridge Learning Center','')")
        assert planner.historical_filed_name_changes(conn, reuse.LookupChanges(), reuse.LookupChanges()) == {
            "first_pass_filings": 0, "candidate_identity_filings": 0}


def test_staged_filing_preview_reproduces_xml_impact(tmp_path):
    main, work = workspace(tmp_path / "installed")
    delta = tmp_path / "extracted.db"
    xml = tmp_path / "xml"
    xml.mkdir()
    for object_id, amount in (("123", 25), ("456", 50)):
        (xml / f"{object_id}_public.xml").write_text(f"""<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd>
            <TaxYr>2024</TaxYr><Filer><EIN>555555555</EIN><BusinessName><BusinessNameLine1Txt>Eastern River</BusinessNameLine1Txt>
            <BusinessNameLine2Txt>Trust</BusinessNameLine2Txt></BusinessName></Filer></ReturnHeader><ReturnData><IRS990/>
            <IRS990ScheduleI><RecipientTable><CashGrantAmt>{amount}</CashGrantAmt></RecipientTable></IRS990ScheduleI>
            </ReturnData></Return>""", encoding="utf-8")
    with closing(sqlite3.connect(delta)) as db:
        loader.build_schema(db)
        assert loader.load_data(db, [xml], 1, 1, 1) == 2
    with closing(sqlite3.connect(main)) as db:
        db.row_factory = sqlite3.Row
        loader.build_schema(db)
        ai.create_decision_schema(db)
        db.execute("ATTACH DATABASE ? AS work", (str(work),))
        db.execute("INSERT INTO returns(filing_id) VALUES (' 456_PUBLIC ')")
        db.execute("INSERT INTO grants(id,filing_id,business_name_line1_txt) VALUES(1,'old','Eastern River Trust')")
        reference = planner.plan(db, [xml])
        assert reference["xml"] == {"total": 2, "selected": 1, "skipped_existing": 1, "skipped_duplicate_input": 0}
        assert reference["new_grant_rows"] == reference["historical_first_pass_grants_to_check"] == 1
        assert planner.plan(db, staged_filings_db=delta) == reference
        with pytest.raises(ValueError, match="separate"):
            planner.plan(db, staged_filings_db=main)
        with closing(sqlite3.connect(delta)) as extracted:
            extracted.execute("INSERT INTO grants(filing_id) VALUES('missing')")
            extracted.commit()
        with pytest.raises(ValueError, match="parent filing"):
            planner.plan(db, staged_filings_db=delta)


def test_staged_release_bootstrap_then_incremental(tmp_path, monkeypatch):
    # Run the real maintenance commands on tiny databases. All BMF inputs are local.
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    prior, baseline, next_main = [tmp_path / name for name in ("legacy.db","baseline.db","next.db")]
    prior_work, work, next_work = [tmp_path / name for name in ("legacy-work.db","work.db","next-work.db")]
    raw_main(prior)
    sqlite3.connect(prior_work).close()
    clone_fixture(prior, baseline)
    bmf = tmp_path / "bmf"
    archive = tmp_path / "imports"
    archive.mkdir()
    bmf_files(bmf, [("888888888","Copper Path","","","","OR","","active")])
    def flags(old, old_work, target, target_work, directory):
        return ["--prior-db", str(old), "--prior-work-db", str(old_work), "--db", str(target),
                "--work-db", str(target_work), "--bmf-dir", str(bmf), "--run-dir", str(directory), "--archive-root", str(archive)]
    first = flags(prior, prior_work, baseline, work, tmp_path / "seed")
    assert stage.main(first + ["--bootstrap"]) == 0
    assert not work.exists() and not (tmp_path / "seed").exists()
    # The production reserve is exercised separately, with a simulated small volume.
    assert stage.main(first + ["--bootstrap","--execute","--min-free-gib","0","--ai","--ai-min-total-amount","1000000"]) == 0
    empty = json.loads((tmp_path / "seed" / "run-state.json").read_text())
    assert empty["eligible_packets"] == 0 and "ai" not in empty["completed_seconds"]
    clone_fixture(baseline, next_main)
    with closing(sqlite3.connect(next_main)) as conn:
        conn.execute("INSERT INTO grants (id,filing_id,business_name_line1_txt,cash_grant_amt) VALUES (5,'grantor','Copper Path',501)")
        conn.commit()
    second = flags(baseline, work, next_main, next_work, tmp_path / "second")
    assert stage.main(second + ["--execute","--min-free-gib","0"]) == 0
    state = json.loads((tmp_path / "second" / "run-state.json").read_text())
    assert state["verified"] and "ai" not in state["completed_seconds"]
    assert "reused=" in (tmp_path / "second" / "matching.log").read_text(encoding="utf-8")
    with closing(sqlite3.connect(next_work)) as conn:
        assert conn.execute("SELECT grant_count,total_amount FROM grant_recipient_signature WHERE recipient_name='Copper Path'").fetchone() == (2, 531)
    assert stage.main(second + ["--execute","--min-free-gib","0","--resume"]) == 0
    configured = [(name, cmd) for name, cmd in stage.commands(stage.arguments(second + ["--ai","--ai-min-total-amount","500"]))]
    export = dict(configured)["export_ai"]
    assert export[export.index("--min-total-amount") + 1] == "500.0"
    start = export.index("--changed-since") + 1
    assert export[start:start + 2] == [str(baseline), str(work)]
    backlog = dict(stage.commands(stage.arguments(second + ["--ai", "--ai-include-backlog"])))["export_ai"]
    assert "--changed-since" not in backlog
    assert "--changed-since" not in dict(stage.commands(stage.arguments(first + ["--bootstrap", "--ai"])))["export_ai"]
    with pytest.raises(SystemExit):
        stage.arguments(second + ["--ai-include-backlog"])
    assert "--regenerate" not in export and "--stop-on-error" in dict(configured)["ai"]


def test_low_disk_refuses_before_staging(tmp_path, monkeypatch):
    monkeypatch.setattr(stage.shutil, "disk_usage", lambda path: SimpleNamespace(free=202*stage.GIB))
    with pytest.raises(RuntimeError, match="200 GiB"):
        stage.check_space([tmp_path], 200)


def test_disk_reserve_stops_nested_staging_worker(tmp_path, monkeypatch):
    import sys
    import time

    helper = tmp_path / "worker.py"
    helper.write_text("""from pathlib import Path
import subprocess,sys,time
root = Path(__file__).parent
if 'nested' in sys.argv:
    subprocess.run([sys.executable, __file__], check=True)
else:
    for i in range(100):
        if (root/'stop').exists():
            break
        with (root/'heartbeat').open('ab') as data:
            data.write(b'x')
        time.sleep(.1)
""", encoding="utf-8")
    heartbeat = tmp_path / "heartbeat"

    def reached_reserve(paths, reserve):
        if heartbeat.is_file():
            raise RuntimeError("fixture reached its disk reserve")

    monkeypatch.setattr(stage, "check_space", reached_reserve)
    try:
        with (tmp_path / "stage.log").open("w") as log, pytest.raises(RuntimeError, match="fixture reached"):
            stage.run_step([sys.executable, str(helper), "nested"], log, [tmp_path], 200)
        size = heartbeat.stat().st_size
        time.sleep(.45)
        assert size and heartbeat.stat().st_size == size
    finally:
        (tmp_path / "stop").touch()
