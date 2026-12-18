"""App-scoped access to a private, optionally shared account directory."""
import os
from pathlib import Path

from access.store import AccountError, Store


def configured_store(app_id="irs990", directory=None):
    default = Path.home() / ".local" / "share" / "irs990" / "access"
    path = Path(directory or os.getenv("IRS_AUTH_DIR") or default).expanduser()
    if not path.is_absolute():
        raise AccountError("Use an absolute account directory.")
    store = Store(path, app_id)
    blocked = [Path(__file__).resolve().parents[1], Path("/opt/irs990-releases").resolve()]
    for key in ("IRS_DB_PATH", "IRS_GRANT_REVIEW_DB_PATH", "IRS_GRANT_WORK_DB_PATH",
                "IRS_RISK_NETWORK_DB_PATH", "IRS_BASE_GRAPH_DB_PATH", "IRS_SCREENING_DB_PATH",
                "IRS_XML_INVENTORY_PATH", "OLMS_DB_PATH", "FAC_DB_PATH", "IRS_XML_ROOT"):
        raw = os.getenv(key)
        if raw:
            item = Path(raw).expanduser().resolve()
            blocked.append(item if key == "IRS_XML_ROOT" else item.parent)
    if any(store.path.is_relative_to(root) for root in blocked) or any(
            (p / ".git").exists() for p in store.path.parents):
        raise AccountError("Keep the private account directory outside code, releases and research data.")
    return store
