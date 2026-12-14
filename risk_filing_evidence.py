"""Per-filing risk evidence, extracted identically at import and on legacy XML reads.

One versioned record per full 990 or 990-EZ, including superseded filings. Never
infer a negative answer or a zero amount from an absent field. Part III of
Schedule I is aggregate aid, kept separately from grant recipient identities.
"""

from contextlib import closing
import hashlib
import json
import sqlite3
from xml.etree import ElementTree as ET
import zlib

import grant_filer_names
import schedule_r


VERSION = 1
DDL = """CREATE TABLE IF NOT EXISTS risk_filing_evidence (
  filing_id TEXT PRIMARY KEY, version INTEGER NOT NULL, payload BLOB NOT NULL
) WITHOUT ROWID;"""

_GOVERNANCE = {
    "family_business_relationships": "FamilyOrBusinessRlnInd",
    "material_diversion": "MaterialDiversionOrMisuseInd",
    "minutes_governing_body": "MinutesOfGoverningBodyInd",
    "minutes_committees": "MinutesOfCommitteesInd",
    "form990_provided_to_board": "Form990ProvidedToGvrnBodyInd",
    "conflict_policy": "ConflictOfInterestPolicyInd",
    "whistleblower_policy": "WhistleblowerPolicyInd",
    "document_retention_policy": "DocumentRetentionPolicyInd",
    "financial_statements_audited": "FSAuditedInd",
    "audit_committee": "AuditCommitteeInd",
    "federal_grant_audit_required": "FederalGrantAuditRequiredInd",
    "federal_grant_audit_performed": "FederalGrantAuditPerformedInd",
}


def _text(node, name):
    if node is None:
        return None
    return (node.findtext("{*}" + name) or "").strip() or None


def _flag(node, name):
    val = (_text(node, name) or "").lower()
    if val in ("1", "true", "t", "x", "yes", "y"):
        return True
    if val in ("0", "false", "f", "no", "n"):
        return False
    return None


def _amount(node, name):
    return _integer(_text(node, name))


def _integer(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _name_lines(node, group):
    name = node.find("{*}" + group)
    return _text(name, "BusinessNameLine1Txt"), _text(name, "BusinessNameLine2Txt")


def _name(node, group):
    return " ".join(filter(None, _name_lines(node, group))) or None


def ez_balances(form):
    """990-EZ Part II lines 25 and 26. The same tags occur in cash and other rows."""
    def line(group):
        node = form.find("{*}" + group) if form is not None else None
        return {"boyamt": _amount(node, "BOYAmt"), "eoyamt": _amount(node, "EOYAmt")}

    return line("Form990TotalAssetsGrp"), line("SumOfTotalLiabilitiesGrp")


# One description drives field extraction, migrations and insertion. Do not put
# business names into person_nm, which is indexed for individual lookups.
EXCESS = "irs990_schedule_l_disqualified_person_ex_bnft_tr_grp"
LOANS = "irs990_schedule_l_loans_btwn_org_interested_prsn_grp"
ASSISTANCE = "irs990_schedule_l_grnt_asst_bnft_interested_prsn_grp"
BUSINESS = "irs990_schedule_l_bus_tr_involve_interested_prsn_grp"
L_GROUPS = {
    EXCESS: ("DisqualifiedPersonExBnftTrGrp", "excess_transactions", {
        "rln_disqualified_person_org_txt": ("RlnDisqualifiedPersonOrgTxt", "relationship"),
        "transaction_corrected_ind": ("TransactionCorrectedInd", "corrected"),
        "transaction_desc": ("TransactionDesc", "description"),
    }),
    LOANS: ("LoansBtwnOrgInterestedPrsnGrp", "loans", {
        "relationship_with_org_txt": ("RelationshipWithOrgTxt", "relationship"),
        "original_principal_amt": ("OriginalPrincipalAmt", "original"),
        "balance_due_amt": ("BalanceDueAmt", "balance"),
        "loan_purpose_txt": ("LoanPurposeTxt", "purpose"),
        "loan_from_organization_ind": ("LoanFromOrganizationInd", "from_org"),
        "loan_to_organization_ind": ("LoanToOrganizationInd", "to_org"),
        "default_ind": ("DefaultInd", "default"),
        "board_or_committee_approval_ind": ("BoardOrCommitteeApprovalInd", "approved"),
        "written_agreement_ind": ("WrittenAgreementInd", "written"),
    }),
    ASSISTANCE: ("GrntAsstBnftInterestedPrsnGrp", "insider_assistance", {
        "relationship_with_org_txt": ("RelationshipWithOrgTxt", "relationship"),
        "cash_grant_amt": ("CashGrantAmt", "amount"),
        "type_of_assistance_txt": ("TypeOfAssistanceTxt", "type"),
        "assistance_purpose_txt": ("AssistancePurposeTxt", "purpose"),
    }),
    BUSINESS: ("BusTrInvolveInterestedPrsnGrp", "business_transactions", {
        "relationship_description_txt": ("RelationshipDescriptionTxt", "relationship"),
        "transaction_amt": ("TransactionAmt", "amount"),
        "transaction_desc": ("TransactionDesc", "description"),
        "sharing_of_revenues_ind": ("SharingOfRevenuesInd", "sharing"),
    }),
}


def l_columns(table):
    return ("person_nm", *L_GROUPS[table][2], "business_name_line1_txt",
            "business_name_line2_txt", "placeholder_ind")


def l_schema(table):
    return [(col, "NUMERIC" if col.endswith("_amt") else "TEXT") for col in l_columns(table)]


def l_create(table):
    columns = ", ".join(f"{name} {kind}" for name, kind in l_schema(table))
    return f"""CREATE TABLE IF NOT EXISTS {table} (
        id INTEGER PRIMARY KEY AUTOINCREMENT, filing_id TEXT NOT NULL, {columns});"""


def schedule_l(root, filing_id):
    """Keep raw form lines, including negative checkboxes, for reproducible review."""
    tables = {table: [] for table in L_GROUPS}
    evidence = {group: [] for _, group, _ in L_GROUPS.values()}
    for sched in root.findall("./{*}ReturnData/{*}IRS990ScheduleL"):
        for table, (tag, group, fields) in L_GROUPS.items():
            for node in sched.findall("{*}" + tag):
                party = node.find("{*}NameOfInterested")
                if party is None:
                    party = node
                first, second = _name_lines(party, "BusinessName")
                person = _text(party, "PersonNm")
                row = dict(filing_id=filing_id, person_nm=person,
                           business_name_line1_txt=first, business_name_line2_txt=second)
                item = dict(person=person, business=" ".join(filter(None, (first, second))) or None)
                for col, (name, key) in fields.items():
                    row[col] = _text(node, name)
                    reader = _flag if col.endswith("_ind") else _amount if col.endswith("_amt") else _text
                    item[key] = reader(node, name)
                # Empty templates can contain only negative checkboxes. Keep
                # the raw answers and preserve any unrecognized populated detail.
                item["placeholder"] = not any(
                    child.tag.rsplit("}", 1)[-1] != "TransactionCorrectedInd"
                    and not (child.tag.endswith("Ind")
                             and _flag(node, child.tag.rsplit("}", 1)[-1]) is False)
                    and any((text or "").strip() for text in child.itertext())
                    for child in node
                )
                row["placeholder_ind"] = "1" if item["placeholder"] else "0"
                tables[table].append(row)
                evidence[group].append(item)
    return tables, evidence


def _schedule_i(data):
    schedules = data.findall("{*}IRS990ScheduleI")
    groups = [item for s in schedules for item in s.findall("{*}GrantsOtherAsstToIndivInUSGrp")]
    aid = [dict(category=_text(g, "GrantTypeTxt"), recipients=_amount(g, "RecipientCnt"),
                cash=_amount(g, "CashGrantAmt"), noncash=_amount(g, "NonCashAssistanceAmt"),
                description=_text(g, "NonCashAssistanceDesc"), valuation=_text(g, "ValuationMethodUsedDesc"))
           for g in groups if len(g)]
    amounts = [_amount(g, field) for s in schedules for g in s.findall("{*}RecipientTable")
               for field in ("CashGrantAmt", "NonCashAssistanceAmt")]
    named = [value for value in amounts if value is not None]
    return dict(schedule_i=bool(schedules), individual_aid=aid, schedule_i_org_total=sum(named) if named else None,
                grant_records=_flag(schedules[0], "GrantRecordsMaintainedInd") if schedules else None)


def _schedule_r(data, rows):
    """Use exactly the rows and name scopes available in Schedule R search."""
    part_one = schedule_r.BY_TAG["IdDisregardedEntitiesGrp"]
    owners = []
    for row in rows[part_one.table]:
        owners.append(dict(
            ein=row.get("ein"),
            name=" ".join(filter(None, map(row.get, part_one.names))) or None,
            controller=" ".join(filter(None, map(row.get, schedule_r.CONTROLLER))) or None,
            activity=row.get("primary_activities_txt"),
            assets=_integer(row.get("end_of_year_assets_amt")),
            income=_integer(row.get("total_income_amt")),
        ))
    related = ("IdRelatedTaxExemptOrgGrp", "IdRelatedOrgTxblPartnershipGrp", "IdRelatedOrgTxblCorpTrGrp")
    return dict(schedule_r=data.find("{*}IRS990ScheduleR") is not None, ownership=owners,
                schedule_r_related_rows=sum(len(rows[schedule_r.BY_TAG[tag].table]) for tag in related))


def _audit_basis(form):
    node = form.find("{*}FSAuditedBasisGrp")
    separate = _flag(node, "SeparateBasisFinclStmtInd")
    consolidated = _flag(node, "ConsolidatedBasisFinclStmtInd")
    if (separate and consolidated) or _flag(node, "ConsolAndSepBasisFinclStmtInd"):
        return "both"
    return "separate" if separate else "consolidated" if consolidated else None


def extract(root, filing_id, digest, *, l_evidence=None, r_rows=None):
    header = root.find("{*}ReturnHeader")
    data = root.find("{*}ReturnData")
    kind = _text(header, "ReturnTypeCd")
    if kind not in ("990", "990EZ") or data is None:
        return None
    form = data.find("{*}IRS" + kind)
    if form is None:
        return None
    if l_evidence is None:
        _, l_evidence = schedule_l(root, filing_id)
    if r_rows is None:
        r_rows = schedule_r.extract(root, filing_id)
    ez = kind == "990EZ"
    governance = {key: _flag(form, tag) for key, tag in _GOVERNANCE.items()}
    for key, primary, secondary in (
        ("voting_members", "VotingMembersGoverningBodyCnt", "GoverningBodyVotingMembersCnt"),
        ("independent_members", "VotingMembersIndependentCnt", "IndependentVotingMemberCnt"),
    ):
        count = _amount(form, primary)
        governance[key] = _amount(form, secondary) if count is None else count
    assets, liabilities = ez_balances(form if ez else None)
    totals = form.find("{*}TotalFunctionalExpensesGrp")
    officers = [dict(name=_text(g, "PersonNm") or _name(g, "BusinessName"), title=_text(g, "TitleTxt"),
                     from_org=_amount(g, "ReportableCompFromOrgAmt"),
                     from_related=_amount(g, "ReportableCompFromRltdOrgAmt"), other=_amount(g, "OtherCompensationAmt"),
                     director=_flag(g, "IndividualTrusteeOrDirectorInd"), officer=_flag(g, "OfficerInd"),
                     institutional=_flag(g, "InstitutionalTrusteeInd"),
                     former=_flag(g, "FormerOfcrDirectorTrusteeInd"))
                for g in form.findall("{*}Form990PartVIISectionAGrp") if len(g)]
    narratives = [dict(reference=_text(g, "FormAndLineReferenceDesc"), text=_text(g, "ExplanationTxt"))
                  for g in data.findall("{*}IRS990ScheduleO/{*}SupplementalInformationDetail") if len(g)]
    amendment = " ".join(n["text"] for n in narratives if n["text"] and "AMEND" in (n["reference"] or "").upper())
    subsection = grant_filer_names.filed_subsection(root)
    return dict(
        filing_id=filing_id, xml_sha256=digest, ein=_text(header.find("{*}Filer"), "EIN"),
        tax_year=_amount(header, "TaxYr") or _amount(header, "TaxYear"), return_type=kind,
        period_start=_text(header, "TaxPeriodBeginDt"), period_end=_text(header, "TaxPeriodEndDt"),
        return_ts=_text(header, "ReturnTs") or _text(header, "ReturnTimestamp") or _text(header, "ReceivedDt"),
        amended=_flag(form, "AmendedReturnInd") is True or _flag(header, "AmendedReturnInd") is True,
        amendment_summary=amendment or None, narratives=narratives, governance=governance,
        is_501c3=subsection == 3 if subsection else _flag(form, "Organization501c3Ind"),
        voting_members=governance["voting_members"], independent_members=governance["independent_members"],
        directors=sum((o["director"] is True or o["institutional"] is True)
                      and not o["former"] for o in officers) if officers else None,
        officer_pay=officers,
        separate_audit=_flag(form, "IndependentAuditFinclStmtInd"),
        consolidated_audit=_flag(form, "ConsolidatedAuditFinclStmtInd"),
        audited=governance["financial_statements_audited"], audit_basis=_audit_basis(form),
        disregarded_entity=_flag(form, "DisregardedEntityInd"), related_entity=_flag(form, "RelatedEntityInd"),
        controlled_entity=_flag(form, "RelatedOrganizationCtrlEntInd"),
        excess_current=_flag(form, "EngagedInExcessBenefitTransInd"),
        excess_prior=_flag(form, "PYExcessBenefitTransInd"),
        lobbying=_flag(form, "LobbyingActivitiesInd"), schedule_c=data.find("{*}IRS990ScheduleC") is not None,
        lobbying_fees=_amount(form.find("{*}FeesForServicesLobbyingGrp"), "TotalAmt"),
        government_grants=_amount(form, "GovernmentGrantsAmt"),
        grants_paid=_amount(form, "GrantsAndSimilarAmountsPaidAmt" if ez else "CYGrantsAndSimilarPaidAmt"),
        grants_domestic_org=_amount(form.find("{*}GrantsToDomesticOrgsGrp"), "TotalAmt"),
        grants_domestic_individual=_amount(form.find("{*}GrantsToDomesticIndividualsGrp"), "TotalAmt"),
        grants_foreign=_amount(form.find("{*}ForeignGrantsGrp"), "TotalAmt"),
        revenue=_amount(form, "TotalRevenueAmt" if ez else "CYTotalRevenueAmt"),
        expenses=_amount(form, "TotalExpensesAmt" if ez else "CYTotalExpensesAmt"),
        program_expenses=_amount(totals, "ProgramServicesAmt"), management_expenses=_amount(totals, "ManagementAndGeneralAmt"),
        fundraising_expenses=_amount(totals, "FundraisingAmt"),
        prior_adjustment=_amount(form, "PriorPeriodAdjustmentsAmt"),
        assets_boy=assets["boyamt"] if ez else _amount(form, "TotalAssetsBOYAmt"),
        assets=assets["eoyamt"] if ez else _amount(form, "TotalAssetsEOYAmt"),
        liabilities_boy=liabilities["boyamt"] if ez else _amount(form, "TotalLiabilitiesBOYAmt"),
        liabilities=liabilities["eoyamt"] if ez else _amount(form, "TotalLiabilitiesEOYAmt"),
        net_assets=_amount(form, "NetAssetsOrFundBalancesEOYAmt"),
        land_equipment=_amount(form.find("{*}LandBldgEquipBasisNetGrp"), "EOYAmt"),
        other_securities=_amount(form.find("{*}InvestmentsOtherSecuritiesGrp"), "EOYAmt"),
        **_schedule_i(data), **_schedule_r(data, r_rows), **l_evidence,
    )


def encode(record):
    if record is None:
        return None
    return zlib.compress(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode(), 1)


def installed(conn):
    return bool(conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' "
                             "AND name='risk_filing_evidence'").fetchone())


def ez_totals_key(conn, alias):
    """SQL join key for EZ Part II rows imported with the corrected paths.

    The evidence row and scoped balance-sheet totals are written atomically.
    The table itself can exist even when older filings have not been reprocessed.
    """
    if not installed(conn):
        return "NULL"
    return (f"(SELECT e.filing_id FROM main.risk_filing_evidence e "
            f"WHERE e.filing_id={alias}.filing_id AND e.version={VERSION})")


def _matches(record, meta):
    return (isinstance(record, dict)
            and all(record.get(k) == v for k, v in meta.items() if v is not None))


def _unavailable(meta, reason):
    return dict(meta, available=False, source=None, reason=reason)


def _legacy(conn, missing):
    """Read only inventory-approved originals for these exact filing IDs."""
    from queries import _filing_sources as sources

    result = {}
    try:
        groups = {}
        if sources.SOURCE_INVENTORY_DB_PATH.is_file():
            with closing(sources.open_inventory()) as inv:
                groups = sources.inventory_groups(inv, missing)
    except (OSError, sqlite3.Error):
        return {fid: _unavailable(meta, "missing") for fid, meta in missing.items()}
    for fid, meta in missing.items():
        rows = groups.get(fid, [])
        exact = [r for r in rows if r[0] == fid]
        if rows and not exact:
            result[fid] = _unavailable(meta, "identity_mismatch")
            continue
        if exact and all(r[6] for r in exact):
            result[fid] = _unavailable(meta, "quarantined")
            continue
        try:
            path = sources.preferred_inventory_source(exact, fid, main_db=conn)
            if path is None:
                result[fid] = _unavailable(meta, "missing")
                continue
            if path.stem != fid:
                result[fid] = _unavailable(meta, "identity_mismatch")
                continue
            raw = path.read_bytes()
            record = extract(ET.fromstring(raw), fid, hashlib.sha256(raw).hexdigest())
        except OSError:
            result[fid] = _unavailable(meta, "missing")
        except (ET.ParseError, LookupError, ValueError):
            result[fid] = _unavailable(meta, "parse_error")
        else:
            if _matches(record, meta):
                result[fid] = dict(record, available=True, source="xml", reason=None)
            else:
                result[fid] = _unavailable(meta, "identity_mismatch")
    return result


def load(conn, ein, years, *, include_prior=True):
    """Resolve evidence for the selected filings of one EIN, never pooling versions.

    New and pre-migration filings may coexist during incremental imports. Bind
    both sources to the returns index and, where available, the import digest.
    """
    wanted = {str(y["filing_id"]): y for y in years if y.get("filing_id")}
    result = {fid: _unavailable(dict(y, filing_id=fid, ein=ein, prior=[]), "not_found")
              for fid, y in wanted.items()}
    columns = {r[1] for r in conn.execute("PRAGMA main.table_info(returns)")}
    if not wanted or not ein or not {"filing_id", "ein", "return_type", "tax_year"} <= columns:
        return result
    years = {y["tax_year"] for y in wanted.values() if y.get("tax_year")}
    if not years:
        return result
    stored = installed(conn)
    hash_table = {r[1] for r in conn.execute(f"PRAGMA main.table_info({grant_filer_names.FACTS})")}
    digest = "NULL"
    if {"xml_sha256", "filing_id"} <= hash_table:
        digest = (f"(SELECT xml_sha256 FROM main.{grant_filer_names.FACTS} f "
                  "WHERE f.filing_id=r.filing_id)")
    period = "r.period_end" if "period_end" in columns else "NULL"
    stamp = "r.return_ts" if "return_ts" in columns else "NULL"
    amended = "COALESCE(r.amended_return_ind,'0')" if "amended_return_ind" in columns else "0"
    sql = f"""SELECT r.filing_id, r.tax_year, r.return_type, {period}, {stamp}, {digest},
                     {amended} AS amended
              FROM main.returns r WHERE r.ein=? AND r.tax_year IN ({','.join('?' for _ in years)})
              ORDER BY 5, amended, r.filing_id"""
    metadata = {}
    missing = {}
    records = {}
    for fid, year, kind, period, stamp, digest, _ in conn.execute(sql, (ein, *years)):
        fid = str(fid)
        if not include_prior and fid not in wanted:
            continue
        meta = dict(filing_id=fid, ein=ein, tax_year=year, return_type=kind,
                    period_end=period, return_ts=stamp, xml_sha256=digest)
        metadata[fid] = meta
        if kind not in ("990", "990EZ"):
            records[fid] = _unavailable(meta, "unsupported")
            continue
        if stored:
            row = conn.execute("SELECT payload FROM main.risk_filing_evidence "
                               "WHERE filing_id=? AND version=?", (fid, VERSION)).fetchone()
            if row:
                try:
                    record = json.loads(zlib.decompress(row[0]))
                except (zlib.error, ValueError, TypeError):
                    record = None
                if _matches(record, meta):
                    records[fid] = dict(record, available=True, source="stored", reason=None)
                    continue
        missing[fid] = meta
    if missing:
        records.update(_legacy(conn, missing))
    earlier = {}
    for fid, meta in metadata.items():
        rec = records[fid]
        key = (meta["tax_year"], meta["return_type"], meta["period_end"])
        if fid in wanted:
            expected = {k: wanted[fid].get(k) for k in ("tax_year", "return_type", "period_start", "period_end")}
            if rec["available"] and not _matches(rec, expected):
                rec = _unavailable(meta, "identity_mismatch")
            prior = [r for r in earlier.get(key, ()) if not r["available"] or (
                rec.get("period_start") and r.get("period_start") == rec["period_start"])]
            result[fid] = dict(rec, prior=prior)
        if include_prior and meta["period_end"]:
            earlier.setdefault(key, []).append(rec)
    return result
