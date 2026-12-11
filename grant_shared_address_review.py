"""Read-only escalation for a shared address. A result can only request human review."""
from pathlib import Path
from xml.etree import ElementTree as ET
from functools import lru_cache
from hashlib import sha256
from grant_evidence_keys import name_key, valid_ein
from grant_pilot_headers import _verify
from grant_pilot_evidence import MAX_SITE
from grant_final_rules import canonical


def titles(payee):
    parts = payee.split(" DBA ")
    if len(parts) == 1:
        return "", name_key(payee)
    if len(parts) == 2 and all(name_key(x) for x in parts):
        return tuple(name_key(x) for x in parts)
    return "", ""


def equal(a, b):
    return bool(a and b and a.replace(" ", "") == b.replace(" ", ""))


def binds(payee, legal, alias):
    main, title = titles(payee)
    return bool(len(title.replace(" ", "")) >= 7 and equal(title, name_key(alias))
                and (not main or equal(main, name_key(legal))))


def _dba(path):
    with path.open("rb") as source:
        raw = source.read(16 * 1024**2 + 1)
    if len(raw) > 16 * 1024**2 or b"\0" in raw or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("unsupported document")
    doc = ET.fromstring(raw)
    for node in doc.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    if doc.tag != "Return" or len(doc.findall("ReturnData")) != 1:
        raise ValueError("ambiguous return")
    forms = doc.findall("ReturnData/IRS990")
    groups = doc.findall("ReturnData/IRS990/DoingBusinessAsName")
    if len(groups) > 1 or len(forms) > 1:
        raise ValueError("ambiguous DBA")
    if not groups:
        return "", sha256(raw).hexdigest()
    group = groups[0]
    if ([c.tag for c in group] not in (["BusinessNameLine1Txt"],
            ["BusinessNameLine1Txt", "BusinessNameLine2Txt"]) or any(len(c) for c in group)):
        raise ValueError("ambiguous DBA fields")
    return " ".join(c.text or "" for c in group).strip(), sha256(raw).hexdigest()


def filed_alias_review(main, evidence, root, item, owner, holds):
    """Only exact-site co-tenants can be escalated. Retain the original hold."""
    if set(holds) != {"shared_site_no_same_year_return"}:
        return {"reason": "preserve_hold"}
    if (not item["years"] or not item["place"] or owner not in item["eids"]
            or owner in set(item["donors"]) | set(item["target_donors"])):
        return {"reason": "ineligible"}
    years = set(item["years"])
    if not main.execute("SELECT 1 FROM canonical_by_ein_year WHERE ein=? AND tax_year<? LIMIT 1",
                        (owner,min(years))).fetchone():
        return {"reason": "no_earlier_return"}
    root = Path(root).resolve()
    @lru_cache(None)
    def read(ein, year):
        rows = main.execute("""SELECT y.filing_id,r.source_file FROM canonical_by_ein_year y JOIN returns r
             ON r.filing_id=y.filing_id AND r.ein=y.ein AND r.tax_year=y.tax_year
             WHERE y.ein=? AND y.tax_year=?""", (ein,year)).fetchall()
        # A grantor return may veto an alias collision but can never supply the recipient proof.
        if len(rows) != 1 or (ein == owner and rows[0][0] in item["filings"]):
            raise ValueError("missing or ambiguous filing")
        fid, path = rows[0]
        _, h = _verify((root,fid,path,ein,year,{(ein,year)}))
        if h["issue"]:
            raise ValueError("invalid header")
        alias, checksum = _dba(root/h["path"])
        return dict(h, alias=alias, sha256=checksum, filing=fid)
    checked = []
    try:
        for y in sorted(years):
            h = read(owner,y)
            if h["place"] != item["place"]:
                return dict(reason="address_differs",year=y)
            if not binds(item["label"], h["name"], h["alias"]):
                return dict(reason="no_filed_alias_match",year=y)
            checked.append(h)
        rows = evidence.execute("""SELECT ein,label,yr,kind,ref FROM profile INDEXED BY profile_site
             WHERE place<>'' AND place=? AND (kind='return' OR (kind='bmf_name' AND active=1))
             LIMIT ?""",(item["place"],MAX_SITE+1)).fetchall()
        if len(rows)>MAX_SITE:
            return dict(reason="crowded_site")
        wanted = {s.replace(" ", "") for s in (*titles(item["label"]), name_key(checked[0]["name"])) if s}
        rivals = set()
        for eid, label, yr, kind, ref in rows:
            if eid == owner:
                continue
            if not eid or valid_ein(eid) != eid:
                return dict(reason="unidentified_neighbor")
            if kind == "return" and (not yr or not any(abs(y-yr)<=1 for y in years)
                                     or not canonical(main,eid,yr,ref)):
                continue
            rivals.add(eid)
            labels = [label]
            if kind == "return":
                rival = read(eid,yr)
                labels.extend([name_key(rival["alias"]),name_key(rival["name"]),name_key(rival["dba"])])
            if any(label and label.replace(" ", "") in wanted for label in labels):
                return dict(reason="related_identity",rival=eid)
        if not rivals:
            return dict(reason="missing_site_context")
        return dict(reason="filed_dba_review",proof=checked,rivals=sorted(rivals))
    except (OSError,ValueError,ET.ParseError):
        return dict(reason="incomplete_xml")
