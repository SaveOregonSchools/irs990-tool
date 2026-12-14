"""Schedule R Parts I–VI. Keep the entity and its controller in separate scopes."""

from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class Group:
    tag: str
    table: str
    category: str
    names: tuple
    columns: tuple


BUSINESS = ("business_name_line1_txt", "business_name_line2_txt")
DISREGARDED = tuple("disregarded_entity_name_" + c for c in BUSINESS)
RELATED = tuple("related_organization_name_" + c for c in BUSINESS)
CONTROLLER = ("direct_controlling_entity_name_line1_txt", "direct_controlling_entity_name_line2_txt")
CONTROL = (*CONTROLLER, "direct_controlling_nacd")
ADDRESS = ("address_line1_txt", "address_line2_txt", "city_nm", "state_abbreviation_cd",
           "zipcd", "province_or_state_nm", "country_cd", "foreign_postal_cd")
ENTITY = ("ein", "primary_activities_txt", *ADDRESS, "legal_domicile_state_cd",
          "legal_domicile_foreign_country_cd")
SHARES = ("ownership_pct", "share_of_total_income_amt", "share_of_eoyassets_amt")
PARTNER = (*SHARES, "ubicode_vamt", "general_or_managing_partner_ind",
           "disproportionate_allocations_ind", "predominant_income_type_txt")

GROUPS = (
    Group("IdRelatedTaxExemptOrgGrp", "irs990_schedule_r_id_related_tax_exempt_org_grp",
          "Related Tax-Exempt Org", BUSINESS,
          (*ENTITY, *BUSINESS, *DISREGARDED, *CONTROL, "controlled_organization_ind",
           "exempt_code_section_txt", "public_charity_status_txt")),
    Group("IdRelatedOrgTxblCorpTrGrp", "irs990_schedule_r_id_related_org_txbl_corp_tr_grp",
          "Related Taxable Corporation/Trust", RELATED,
          (*ENTITY, *RELATED, *BUSINESS, *CONTROL, *SHARES, "controlled_organization_ind", "entity_type_txt")),
    Group("IdRelatedOrgTxblPartnershipGrp", "irs990_schedule_r_id_related_org_txbl_partnership_grp",
          "Related Taxable Partnership", RELATED,
          (*ENTITY, *RELATED, *BUSINESS, *CONTROL, *PARTNER, "controlled_organization_ind")),
    Group("IdDisregardedEntitiesGrp", "irs990_schedule_r_id_disregarded_entities_grp",
          "Disregarded Entity", DISREGARDED,
          (*DISREGARDED, *ENTITY, *CONTROL, "total_income_amt", "end_of_year_assets_amt")),
    Group("TransactionsRelatedOrgGrp", "irs990_schedule_r_transactions_related_org_grp",
          "Transactions with Related Org", BUSINESS,
          (*BUSINESS, "involved_amt", "transaction_type_txt", "method_of_amount_determination_txt")),
    Group("UnrelatedOrgTxblPartnershipGrp", "irs990_schedule_r_unrelated_org_txbl_partnership_grp",
          "Unrelated Taxable Partnership", BUSINESS,
          (*ENTITY, *BUSINESS, *PARTNER, "all_partners_c3s_ind")),
)
BY_TAG = {g.tag: g for g in GROUPS}
BY_TABLE = {g.table: g for g in GROUPS}


def column_type(column):
    return "NUMERIC" if column.endswith(("_amt", "_pct", "_vamt")) else "TEXT"


def create_table(group):
    fields = ",\n  ".join(f"{c} {column_type(c)}" for c in group.columns)
    return f"""CREATE TABLE IF NOT EXISTS {group.table} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filing_id TEXT NOT NULL,
  {fields}
);"""


# XML tag spelling (including acronyms) is significant. Parts II and I both
# use DisregardedEntityName. Part V calls the counterparty OtherOrganizationName.
NAME_TAGS = {"DisregardedEntityName", "RelatedOrganizationName", "OtherOrganizationName", "BusinessName"}
NAME_LINES = {"BusinessNameLine1Txt": 0, "BusinessNameLine2Txt": 1}
ADDRESS_FIELDS = dict(zip(("AddressLine1Txt", "AddressLine2Txt", "CityNm", "StateAbbreviationCd",
                           "ZIPCd", "ProvinceOrStateNm", "CountryCd", "ForeignPostalCd"), ADDRESS))
FIELDS = {
    "EIN": "ein",
    "PrimaryActivitiesTxt": "primary_activities_txt",
    "LegalDomicileStateCd": "legal_domicile_state_cd",
    "LegalDomicileForeignCountryCd": "legal_domicile_foreign_country_cd",
    "DirectControllingNACd": "direct_controlling_nacd",
    "ControlledOrganizationInd": "controlled_organization_ind",
    "ExemptCodeSectionTxt": "exempt_code_section_txt",
    "PublicCharityStatusTxt": "public_charity_status_txt",
    "TotalIncomeAmt": "total_income_amt",
    "EndOfYearAssetsAmt": "end_of_year_assets_amt",
    "OwnershipPct": "ownership_pct",
    "ShareOfTotalIncomeAmt": "share_of_total_income_amt",
    "ShareOfEOYAssetsAmt": "share_of_eoyassets_amt",
    "UBICodeVAmt": "ubicode_vamt",
    "GeneralOrManagingPartnerInd": "general_or_managing_partner_ind",
    "DisproportionateAllocationsInd": "disproportionate_allocations_ind",
    "PredominantIncomeTypeTxt": "predominant_income_type_txt",
    "PredominateIncomeDesc": "predominant_income_type_txt",
    "AllPartnersC3SInd": "all_partners_c3s_ind",
    "EntityTypeTxt": "entity_type_txt",
    "InvolvedAmt": "involved_amt",
    "TransactionTypeTxt": "transaction_type_txt",
    "MethodOfAmountDeterminationTxt": "method_of_amount_determination_txt",
}


def _local(node):
    return node.tag.rsplit("}", 1)[-1]


def _text(node):
    return (node.text or "").strip() or None


def extract_row(group, entry, filing_id):
    row = {"filing_id": filing_id}
    for node in entry:
        tag = _local(node)
        if tag in FIELDS:
            row[FIELDS[tag]] = _text(node)
        elif tag in ("USAddress", "ForeignAddress"):
            for field in node:
                key = ADDRESS_FIELDS.get(_local(field))
                if key:
                    row[key] = _text(field)
        elif tag in NAME_TAGS or tag == "DirectControllingEntityName":
            keys = CONTROLLER if tag == "DirectControllingEntityName" else group.names
            for line in node:
                index = NAME_LINES.get(_local(line))
                if index is not None:
                    row[keys[index]] = _text(line)
                    # Keep the legacy flat and qualified names consistent for
                    # old readers. Never copy a line from a controller here.
                    if keys == RELATED:
                        row[BUSINESS[index]] = row[keys[index]]
                    elif keys == BUSINESS and tag == "DisregardedEntityName":
                        row[DISREGARDED[index]] = row[keys[index]]
    return row


def extract(root, filing_id):
    rows = {g.table: [] for g in GROUPS}
    for schedule in root.findall("./{*}ReturnData/{*}IRS990ScheduleR"):
        for entry in schedule:
            group = BY_TAG.get(_local(entry))
            if group and len(entry):
                row = extract_row(group, entry, filing_id)
                # Some e-files include blank form lines. Keep partial rows,
                # including those with only a zero amount or false indicator.
                if any(row.get(c) is not None for c in group.columns):
                    rows[group.table].append(row)
    return rows


# Maintain the existing expanded view's column order for external consumers.
# The console has its own presentation order and omits the provenance table.
VIEW_FIELDS = (
    "relationship_category", "filing_id", "related_ein", "related_name_line1", "related_name_line2",
    "exempt_code_section_txt", "public_charity_status_txt", "controlled_organization_ind",
    "direct_controlling_nacd", "primary_activities_txt", "address_line1_txt", "address_line2_txt",
    "city_nm", "state_abbreviation_cd", "legal_domicile_state_cd", "country_cd", "foreign_postal_cd",
    *SHARES, "ubicode_vamt", "involved_amt", "transaction_type_txt", "method_of_amount_determination_txt",
    "table_source", *CONTROLLER, "total_income_amt", "end_of_year_assets_amt", "zipcd",
    "province_or_state_nm", "legal_domicile_foreign_country_cd", "entity_type_txt",
    "general_or_managing_partner_ind", "disproportionate_allocations_ind",
    "predominant_income_type_txt", "all_partners_c3s_ind",
)


def projection(group, columns):
    """Project a single part. On older databases, leave unavailable fields NULL."""
    values = {c: "r." + c for c in columns}
    values.update(relationship_category=f"'{group.category}'", filing_id="r.filing_id",
                  related_ein=values.get("ein", "NULL"), table_source=f"'{group.table}'")
    fallback = DISREGARDED if group.names == BUSINESS else BUSINESS
    for i, column in enumerate(group.names):
        name = values.get(column, "NULL")
        if fallback[i] in columns:
            name = f"COALESCE(NULLIF({name},''),r.{fallback[i]})"
        values[f"related_name_line{i+1}"] = name
    return ", ".join(f"{values.get(field, 'NULL')} AS {field}" for field in VIEW_FIELDS)


VIEW = "sched_r_related_orgs_expanded"
VIEW_SQL = f"CREATE VIEW {VIEW} AS\n" + "\nUNION ALL\n".join(
    f"SELECT {projection(g, g.columns)} FROM {g.table} r" for g in GROUPS
) + ";"


def history_path(main):
    return Path(str(main) + ".schedule-r.db")


def attach_history(conn, main):
    """An immutable release can have a corrected sibling without changing its grants or graph."""
    from release_bundle import stamp

    path = history_path(main)
    if not path.exists():
        return False
    before = stamp(path)
    conn.execute("ATTACH ? AS schedule_history", (path.resolve().as_uri() + "?mode=ro&immutable=1",))
    meta = conn.execute("SELECT version,source FROM schedule_history.completion LIMIT 2").fetchall()
    if (len(meta) != 1 or meta[0][0] != 1 or json.loads(meta[0][1]) != stamp(main)
            or before != stamp(path)):
        raise ValueError("Schedule R history is incomplete or belongs to another release")
    conn.execute(f"CREATE TEMP VIEW {VIEW} AS SELECT * FROM schedule_history.{VIEW}")
    return True
