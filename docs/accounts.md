# Access modes and UserMgr deployment

Choose one exact value for `IRS_ACCESS_MODE` in the service environment or a private `.env`. There is no default grant. Missing or invalid configuration leaves the web app closed. Remove obsolete account settings from the **new IRS990 environment only**. Do not alter a shared store or another service's settings.

| Mode | Intended installation | Access |
| --- | --- | --- |
| `standalone` | Private single-user desktop on loopback | Unrestricted Admin functionality. No authentication. Anyone with local access can operate the app. |
| `usermgr` | Protected Linux service behind a trusted HTTPS proxy | UserMgr sign-in, applicable MFA policy, approval and explicit IRS990 grant required. No local credentials or fallback. |

For standalone, set the mode and data paths, then run `python app.py`. Keep the listener on loopback. The app checks the local host and peer and rejects forwarded requests. Use a separate browser profile on a trusted machine. The personal HTTP cookie has HttpOnly and SameSite=Lax. Each browser has isolated Ask state. Never expose this mode through a port forward or shared host.

## Permissions

| Action in protected mode | User | Admin |
| --- | --- | --- |
| Listed research modules, statistics, deep dives, discovery, Fraud & Risk, OLMS and Import Audit | Yes | Yes |
| Validated SQL, generated queries, history, follow-ups, status and cancellation | Own login | Own login |
| Research CSV, print/PDF and filing ZIP | Yes | Yes |
| Select Ask model and complexity | No | Yes |
| Data imports, directory browsing, plugin refresh and operator toolbox link | No | Yes |
| Write to a sealed reviewed release through imports | No | No |

IRS990 Admin and UserMgr administration are independent. **My account** and **Sign out** open UserMgr. Confirm sign-out there to end this login across assigned apps. UserMgr handles credentials, recovery, grants, revocations and account disablement. No anonymous routes serve application content, including static files.

The [route list](../app.py) specifies allowed methods and minimum roles. New plugins are Admin-only until explicitly allowed in [research_access.py](../research_access.py). Preserve the module, field and action checks on every route. Both roles use the same read-only SQL validator. Ordinary users can only call the approved local GGUF at loopback through [the Ask transport](../queries/_ask_model.py). It verifies the model tag and pinned digest before sending prompts. A failed check stops inference. Keep Ollama private and cloud features disabled for this instance. Independently review the model before changing the pin.

## Revisiting research

Research forms submit with CSRF protection and redirect with HTTP 303 to a GET page.
The original `/query/<module>` links still prefill forms. Only reviewed local
queries in [navigation.py](../navigation.py) can run on a results GET. Compact
public filters such as an EIN or organization search can appear in URLs, browser
history and logs. Treat URLs as sensitive. Recheck any new plugin's inputs,
side effects and data sources before adding it to the local list.

People and payee searches, bulk EINs and long filters use an opaque link.
Returning to one reruns the local read with the saved inputs. Ask Database
restores a saved run. Fraud & Risk and Federal Lobbying restore a saved page.
Back and Refresh never resubmit a question or repeat an external lookup.

Temporary links are bound to the browser session, login, role and data release.
The application keeps at most 128 entries and 48 MiB in memory for up to
30 minutes. Eviction, a restart, plugin refresh or loss of the underlying Ask
run can expire a link sooner. An unavailable result returns HTTP 410. Start a
new search to continue. Protected requests still require current UserMgr
authorization, including when returning to a result. Responses use `no-store`.

## Install protected mode

Use a fresh web environment. Keep the existing installation, configuration and immutable data release available for rollback. For an upgrade, use the [identity checklist](identity-migration.md) before granting access.

1. Install [UserMgr](https://github.com/SaveOregonSchools/UserMgr) separately. Follow its [integration guide](https://github.com/SaveOregonSchools/UserMgr/blob/main/docs/integration.md) and verify that the server, client and proxy support **four headers**, per-login grant rotation, `/usermgr/signout` and `Revalidator.is_active`. A three-header deployment is incompatible. Upgrade and test UserMgr first. Never substitute an app cookie, copied SSO cookie or username for a verified login ID.
2. Use a trusted HTTPS hostname restricted to the intended clients. The [Nginx example](irs990.nginx.conf) uses separate origins on the same host. The manager listens on 443 and IRS990 on 7443. Set the manager's `USERMGR_APP_PORTS` to include `{"/irs990/":7443}`, preserving all other approved paths. Review the impact of switching cookie modes with the manager operator before making changes. Avoid sharing this hostname with untrusted services. Cookies can cross HTTPS ports. Keep sibling apps, uploads, toolbox, model ports and internal checks inaccessible from the IRS990 origin.
3. In the UserMgr **server** environment, create a dedicated recheck credential in a new private file. The parent directory must be owner-only. Use the printed digest to add an `irs990` entry to `USERMGR_RECHECK_HASHES` without replacing any other entries. Arrange a coordinated UserMgr restart. Deliver only the IRS990 key file to the IRS990 service, for example through a systemd credential. Never supply UserMgr's database key.

   ```sh
   python -m usermgr recheck-key irs990 /private/irs990/recheck.key
   ```

4. Install the reusable `usermgr-client` wheel from the reviewed UserMgr release in the IRS990 web environment. The tested interface is version 1.0.0. If necessary, build a wheel from a clean, reviewed source distribution using `python -m pip wheel --no-deps --wheel-dir /private/wheels /path/to/UserMgr`. Check the wheel digest against the approved artifact and use its absolute file URI for installation. `USERMGR_CLIENT_URL` is only needed by pip. Keep signing and service keys, private settings, maps, and data outside the checkout and release archive. Disable TLS key logging. Run without a debugger, reloader, diagnostic dumps or request logging that includes URLs, cookies, headers, credentials or bodies.

   ```sh
   export USERMGR_CLIENT_URL=file:///private/wheels/usermgr_client-1.0.0-py3-none-any.whl
   python -m pip install -r requirements-usermgr.txt
   python -m pip check
   python -c "from usermgr_client import Revalidator, trusted_session, register_app"
   ```

5. Configure the service using its existing data paths and the following example values. Use exact lowercase HTTPS origins without paths, trailing slashes or default ports. Use the absolute path of the credential as seen by the service. Do not put the key itself in the environment.

   ```ini
   IRS_ACCESS_MODE=usermgr
   IRS_USERMGR_ORIGIN=https://manager.example.invalid
   IRS_APP_ORIGIN=https://manager.example.invalid:7443
   IRS_USERMGR_RECHECK_KEY_FILE=/run/credentials/irs990.service/recheck.key
   ```

6. Configure a private runtime directory owned by the application with traversal restricted to its dedicated proxy group. Use a private Unix socket accessible only to the service and the trusted authorizing proxy. Verify the effective permissions as the proxy and as an unrelated unprivileged user. Remove alternate listeners. Run one threaded Gunicorn worker so that the ephemeral signing key, result snapshots and cancellation jobs stay together. Restarting clears this state. Never bind the protected app to TCP. The app checks the [Gunicorn socket in the WSGI environment](https://github.com/benoitc/gunicorn/blob/master/gunicorn/http/wsgi.py).

   ```sh
   gunicorn --workers 1 --threads 2 --timeout 300 --umask 007 \
     --bind unix:/run/irs990/app.sock app:app
   ```

7. Start from the [UserMgr proxy instructions](https://github.com/SaveOregonSchools/UserMgr/blob/main/proxy/README.md) for the manager listener. Load the IRS990 example in Nginx's HTTP context, substituting the private bind address, origins, ports, certificate, manager upstream and socket. Check `nginx -V` for SSL and [auth_request](https://nginx.org/en/docs/http/ngx_http_auth_request_module.html). Apply private network restrictions and request, rate and connection limits. Keep the private manager backend inaccessible from the network. Allow the IRS990 backend's direct verified HTTPS rechecks to the configured manager origin. Test `nginx -t` before reloading.
8. The app listener must authorize **every** path under `/irs990/`. Only the manager subrequest receives browser authentication cookies. Construct fresh upstream headers after approval. Forward the four verified `X-UserMgr-` fields (Id, App, Role, Session) and only the signed `irs990_session` app cookie. Allow only that app cookie on the return path. Keep `Secure`, `HttpOnly`, `SameSite=Lax`, no Domain, and `Path=/irs990/`. The proxy strips the mount prefix and sets the exact scheme and prefix for [ProxyFix](https://werkzeug.palletsprojects.com/en/stable/middleware/proxy_fix/). Remove legacy `SCRIPT_NAME` overrides and cookie rewriting. Never forward browser identity headers, SSO cookies or Authorization to Flask.

## Register once

In UserMgr, invite the ID `irs990` at `/irs990/`. Within the invitation window, run this from a trusted private terminal in the IRS990 environment. The origin is operator-controlled.

```sh
python -m access.register --origin https://manager.example.invalid
```

Enter the one-use token at the hidden prompt or pipe it through standard input from a private source. Keep it out of arguments, logs and runtime configuration. The request submits the display name **IRS990** and leaves the application pending. If the response is lost, inspect the registry before retrying. Verify ID, name and path and approve the registration. Test access with disposable grants before assigning real users. Registration never opens the service by itself.

## Verification

- Run `python -m pytest -q` with the development dependencies. For the encrypted integration test use a disposable Python 3.14 environment with both sets of test dependencies and the matching UserMgr server source on `PYTHONPATH`. Run `python -B -m pytest -q tests/test_usermgr_interop.py`. The test creates only synthetic identities and research data. It replaces the network transport with Flask clients.
- At the real proxy, verify anonymous HTML navigation redirects to the fixed UserMgr launch URL. Anonymous API requests must fail with 401, unassigned accounts with 403. Test direct URLs, static assets, forged headers, the internal check, the socket from an unrelated account and all former backend listeners. Confirm an unassigned UserMgr manager cannot enter.
- Use separate browsers for an IRS990 Admin, an ordinary User and a second login for the same user. Check the permission table, rendered links and downloads. Attempt a stale form and a cross-origin POST. Check Ask results, prior questions, continuation, export, status and cancel cannot cross logins. The signed app cookie carries a CSRF token and binding digest only. A new login or role invalidates prior forms.
- On isolated staging, revoke a grant, disable an account, change a role and sign out during model work and large CSV/ZIP transfers. Check again after restoring the grant. Confirm new requests fail when the manager or recheck key is unavailable. Each operation rechecks the verified identity before sending successful responses, while waiting for models and before each download chunk. Discard interrupted transfers. Already delivered bytes and submitted prompts cannot be recalled.
- Verify the [sealed release and monthly checks](automatic-updates.md#package-and-verify-a-future-runtime) independently. Keep the installed frozen runtime and schedule unchanged. The offline probe creates a separate restricted Flask instance. It adds no route, credential or bypass to a serving process.

If any check fails, keep the protected location closed. Restore the prior web code, private environment and proxy as one compatible set, clear browser state and require fresh sign-in after reconciling grants. Preserve shared account and review writes, sealed data and newer receipts. Never use standalone mode as a recovery setting for a protected installation.
