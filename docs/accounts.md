# Accounts and safe deployment

The app requires sign-in. A fresh install has no accounts. Only a terminal operator can initialize or recover the first Admin. Keep the current deployment private until the application, proxy and isolation checks below all pass.

## Permissions

| Action | Signed out | User | Admin |
|---|---|---|---|
| Sign in and load static assets | Yes | Yes | Yes |
| Modules, statistics, deep dives, Fraud & Risk, OLMS including Import Audit | No | Yes | Yes |
| Research, SQL generation, validated manual SQL, follow-ups, status and cancellation | No | Own session | Own session |
| CSV, print or PDF view, filing ZIP | No | Yes | Yes |
| Change own password and sign out | No | Yes | Yes |
| Choose Ask model and complexity | No | No | Yes |
| Manage local accounts, disable access, change role and reset local passwords | No | No | Yes |
| Import, directory browser and plugin refresh | No | No | Yes, subject to the existing safeguards |

A temporary password only permits changing that password and signing out. An Admin cannot import into a sealed reviewed release. Existing SQL checks apply to both roles. Admins cannot use another session’s Ask run ID, history or cancellation token.

## First sign-in

Choose one persistent, owner-only directory for credentials. Keep it out of Git, release rotation, research and XML paths, shared folders and web roots. The default is `~/.local/share/irs990/access`. The CLI and app accept an absolute `IRS_AUTH_DIR` in their environment or local `.env`. Use the same value and OS user for both. The SQLite file is `accounts.sqlite3`. On Linux use directory mode 0700 and file mode 0600. On Windows restrict the directory ACL to the account running the app.

For a private desktop installation, run this once from the checkout with its virtual environment active.

```powershell
python -m access init YOUR_LOGIN
```

On Brad, after review and installation of the new code, set the service environment to `IRS_AUTH_DIR=/var/lib/irs990-accounts` and `IRS_AUTH_SECURE=1`. Use a private terminal and replace `YOUR_LOGIN` with your chosen login name.

```bash
cd /opt/irs990-tool
sudo install -d -m 0700 -o irs990 -g irs990 /var/lib/irs990-accounts
sudo -u irs990 env IRS_AUTH_DIR=/var/lib/irs990-accounts .venv/bin/python -m access init YOUR_LOGIN
```

Enter a unique passphrase of 15–256 characters at the hidden prompts. Never pass a password on the command line or send it in a URL, chat or issue. Initialization refuses to run again for an enrolled app. There is no public registration, bootstrap link or default login.

After the HTTPS and isolation checks, sign in and choose **Accounts → Add an account**. Choose **User** and issue a unique temporary password through a secure channel. Have the recipient replace it before opening reports. The account menu contains **Change password** and **Sign out**. The Accounts page also lets an Admin reset a local password, change a role or disable access. Keep at least one enabled Admin with a permanent password.

## Sessions and settings

- The store uses [Werkzeug scrypt with the OWASP 32 MiB profile](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html#scrypt). Six failed attempts per login name or 40 per connecting address in 15 minutes trigger throttling. Behind a proxy, several people can share one address. Enforce per-client limits at the trusted proxy too.
- Flask signs a session cookie containing a random ID and a CSRF token. The store holds an ID digest, membership and a 12-hour absolute expiry. Login rotates the ID. A worker restart signs everyone out. Password changes invalidate every linked session. Role changes and disablement revoke the affected app’s sessions. Long downloads check access again as chunks are sent. Already delivered bytes and work already submitted to Ollama cannot be recalled. See the [Flask cookie guidance](https://flask.palletsprojects.com/en/stable/web-security/), [OWASP session guidance](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html) and [CSRF guidance](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html).
- Admins choose an Ollama model and complexity on the Ask form. Server operators maintain endpoints, defaults, generation limits and application settings through existing environment and configuration files. No browser may submit a new endpoint or provider to Ask. There is no paid integration.
- User inference goes directly to `127.0.0.1:11434`. Before each prompt, the app checks the installed `qwen3.5:9b` tag, approved digest and local GGUF metadata. It ignores operator selection and environment limits, uses 8,192 context tokens, 80 routing or 1,000 SQL output tokens and a 45-second request cap. A missing or changed model stops inference. Listed deterministic queries, existing validated SQL and other reports still work.
- After an intentional local model upgrade, independently verify the model source and local digest before reviewing a change to `USER_MODEL` and `USER_DIGEST` in `queries/_ask_model.py`. Do not automatically accept a new digest. Keep the Ollama daemon and tag management trusted. A client-side metadata check cannot prevent a compromised daemon from behaving differently.

## Deployment gate

1. Record the current Git revision, service settings, proxy configuration and account backup. Keep the app private. Verify an isolated checkout with `python -m pytest`. Deploy this app alone, including `access/`, `research_access.py`, queries, templates and assets. Preserve the host’s Gunicorn pin, local settings, data paths, XML receipts and grant holds. Keep the authentication directory separate from monthly runtime copies.
2. Keep `app:app` on `127.0.0.1:5000` with one Gunicorn worker, two threads and the existing 300-second timeout. In-memory Ask results, job cancellation and the process signing key depend on one worker. Initialize the Admin privately before the first service start. Restart only the IRS service during the approved cutover.
3. Use a dedicated HTTPS hostname with a trusted certificate, or restrict that HTTPS origin to an authenticated private tunnel. Route only `/irs990/` to the loopback upstream. Deny every other path and prevent access to the toolbox, other virtual hosts, LAN, SSH, raw Gunicorn and Ollama ports. A shared origin with other apps is unsafe even with cookie path scoping. A private network that routes the whole LAN also grants too much access.
4. Preserve the original URI when proxying. Set `SCRIPT_NAME` and `X-Forwarded-Prefix` to `/irs990`, overwrite `X-Forwarded-Proto` with the verified HTTPS scheme, discard competing forwarding headers and trust only the local proxy in Gunicorn. Keep [Nginx cookie rewriting](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_cookie_path) as `proxy_cookie_path / /irs990/` exactly once. Confirm the browser receives `Path=/irs990/`, `Secure`, `HttpOnly` and `SameSite=Lax`. See [Gunicorn proxy deployment](https://docs.gunicorn.org/en/stable/deploy.html). Linux refuses plain HTTP by default. Keep `IRS_AUTH_SECURE=0` for private loopback development only. Never send credentials over the old HTTP route.
5. Use loopback-only Ollama or an isolated instance with cloud features disabled. Review dependencies of other apps before changing the daemon. The [Ollama FAQ](https://docs.ollama.com/faq) covers `OLLAMA_HOST` and `OLLAMA_NO_CLOUD=1`. Verify isolation from the intended remote client. Do not expose port 11434 through a proxy, port forward or tunnel. Check IPv4 and IPv6.
6. Disable proxy caching. Omit query strings, request bodies, cookies, referrers, credential headers and diagnostic dumps from access logs and monitoring. Apply request size, rate and connection limits. Verify a signed-out request for the module directory redirects to sign-in, a signed-out POST is rejected, and the HTTPS sign-in form loads. Verify a disposable User cannot open Accounts, import, browse directories, refresh or reach sibling services. Remove access to the test account. Only then add the intended remote User.

### Release and monthly checks

Use the HTTPS sign-in form as a non-sensitive availability check. A redirect from a protected route alone does not verify data access. For a full rehearsal, `release_bundle.probe_verified_paths` launches the normal verification subprocess. Its Flask client signs in to a disposable instance as a User and submits real CSRF tokens. The monthly rehearsal checks prior, candidate and prior again. Keep `access/` in that runtime. Do not give monitoring a production password or add a trusted address, hidden route, header or environment switch to bypass sign-in.

For older local test-client scripts, import `isolated_application` from `access.probe`. Run the following only in an isolated staging process with verified paths and a private cache. Each client signs in separately. Existing unauthenticated HTTP checks need an interactive session or replacement with these staging checks.

```python
import app
from access.probe import isolated_application

with isolated_application(app.create_app) as staging:
    with staging.test_client() as client:
        base = "https://localhost/irs990/"
        assert client.get("/", base_url=base).status_code == 200
        result = client.post("/query/filings_by_eins", base_url=base,
                             data={"ein_list": "27-2581852,23-7315673"})
        assert result.status_code == 200 and b"272581852" in result.data
```

## Recovery and rollback

Run account commands as the store owner with the same directory setting. For a forgotten password use `python -m access recover YOUR_LOGIN` at the private terminal. This invalidates sessions and clears the account’s failed attempts. It does not change roles or re-enable disabled memberships.

For Brad, choose fresh directory names for each snapshot and restore. The examples assume the deployment layout above.

```bash
cd /opt/irs990-tool
sudo install -d -m 0700 -o irs990 -g irs990 /var/lib/irs990-backups /var/lib/irs990-restore
sudo -u irs990 env IRS_AUTH_DIR=/var/lib/irs990-accounts .venv/bin/python -m access backup /var/lib/irs990-backups/SNAPSHOT
sudo -u irs990 env IRS_AUTH_DIR=/var/lib/irs990-restore/CHECK .venv/bin/python -m access restore /var/lib/irs990-backups/SNAPSHOT
```

Backups contain password hashes for every linked app. Protect and encrypt them. SQLite snapshots check integrity and remove sessions and failed attempts. Restore always writes a fresh database. Verify sign-in privately, reconcile any role changes or disabled accounts since the snapshot, stop all affected apps before switching their directory settings, then restart and retest. Retain the previous store until verified.

For an application rollback, **block remote access first**. The previous release has no login gate. Restore only the previous IRS code, environment and proxy settings, keep the account store and sealed research data intact, and restart only the IRS service. Verify private operation and keep remote access closed.

## Reuse in another app

Use a distinct app ID and the same `access.Store` interface. For independent passwords choose a different private directory. For shared credentials use the same directory on the same host, with one trusted OS identity and compatible schema. Only share a writable directory between apps in the same trust boundary. Compromise of one process could affect the others. Apps needing stronger isolation should use a dedicated identity service.

To opt in a second app, configure it with its own ID, mount, signing key and cookie, register its route permissions with `access.web.install`, and supply its own UI and query validation. From the shared store’s terminal, run `python -m access --app edscanner grant YOUR_LOGIN Admin` and later `python -m access --app edscanner grant COLLEAGUE User`. The first member must be an Admin. Existing identities must have permanent passwords. This shares credentials, with separate sign-ins and roles per app. Only the host operator can link accounts or reset a shared password on behalf of another person. No sibling app is enrolled automatically.

When adding a route, register its methods and minimum role explicitly. Add any new User-facing plugin keys, filters and actions to `research_access.py` and test them. Use the central Ask transport and preserve the Flask request context in background work. A missing context fails closed outside the explicit offline benchmark.
