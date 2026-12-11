"""Plan a non-dispatchable queue from already verified, complete recipient groups."""
from math import isfinite

from grant_evidence_keys import valid_ein
from grant_packet_privacy import inspect_packet
from grant_pilot_packets import present
from grant_review_journal import fingerprint
from release_bundle import require


def screened_row(signature, record, packet, *, grants, amount, membership,
                 protected, excluded, issues, proof_hash):
    """Do not shrink a ballot or drop payments to get past a guard."""
    item = record["input"]
    ids = sorted(item["ids"])
    require(protected is False and not record.get("prior_veto"), "Protected group")
    require(ids and len(set(ids)) == len(ids) and ids == sorted(membership)
            and ids == sorted(g["id"] for g in grants), "Partial or repeated payment")
    require(all(g["verified"] and g["canonical"] == g["filing"] and g["filing"]
                and g["xml_sha256"] and not valid_ein(g.get("reported")) for g in grants),
            "Unverified or previously identified payment")
    values = [tuple(g.get(k) if g.get(k) is not None else 0 for k in ("cash", "noncash"))
              for g in grants]
    require(all(type(n) in (int, float) and isfinite(n) and n >= 0 for row in values for n in row)
            and all(sum(row) > 0 for row in values)
            and sum(map(sum, values)) == amount, "Incomplete amount")
    require(packet == present(packet["case_id"], item, record["facts"]), "Changed packet")
    eids = [r["ein"] for r in packet["candidates"]]
    require(eids and len(eids) == len(set(eids)) and set(eids) == set(item["eids"])
            and all(e and valid_ein(e) == e for e in eids)
            and not set(eids).intersection(excluded), "Invalid or excluded ballot")
    require(set(eids) - set(item["target_donors"]), "Only self-links available")
    legacy = inspect_packet(packet)
    return dict(signature=signature, tag=packet["case_id"], ids=ids, amount=amount,
                candidate_count=len(eids), packet_hash=fingerprint(packet), proof_hash=proof_hash,
                status="identity_hold" if issues else "transport_hold" if legacy["holds"] else "pending",
                issues=sorted(set(issues)), field_review=bool(legacy["review"]))


def summarize(rows, floors):
    """Compute cumulative inclusive thresholds, counting each signature exactly once."""
    rows = list(rows)
    floors = list(floors)
    require(floors and all(type(f) is int and f >= 0 for f in floors)
            and len(set(floors)) == len(floors), "Invalid dollar thresholds")
    seen, ids, tags = set(), set(), set()
    for row in rows:
        require(row["signature"] and row["signature"] not in seen and row["tag"] not in tags
                and row["ids"] and len(set(row["ids"])) == len(row["ids"])
                and not ids.intersection(row["ids"]), "Overlapping groups")
        require(row["status"] in ("pending", "transport_hold", "identity_hold")
                and type(row["amount"]) in (int, float) and isfinite(row["amount"])
                and row["amount"] > 0, "Invalid queue record")
        seen.add(row["signature"])
        ids.update(row["ids"])
        tags.add(row["tag"])

    def metric(group):
        return dict(groups=len(group), grants=sum(len(r["ids"]) for r in group),
                    dollars=sum(r["amount"] for r in group))

    result = {}
    for floor in sorted(floors, reverse=True):
        above = [r for r in rows if r["amount"] >= floor]
        parts = {k: metric([r for r in above if r["status"] == k])
                 for k in ("pending", "transport_hold", "identity_hold")}
        parts["eligible"] = metric([r for r in above if r["status"] != "identity_hold"])
        result[floor] = parts
    return dict(ai_enabled=False, authorized_for_dispatch=False, thresholds=result)
