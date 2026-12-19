# Review IRS990 identities before cutover

Use this offline checklist to prepare UserMgr assignments. The tool only reads a closed copy of a legacy account store. It never opens UserMgr, applies permissions, or reads password hashes, sessions, recovery material or another application's workspace keys. The web app does not load the report.

## Protect the source

1. Confirm which store each installation uses and whether another application shares it. Give each independent store one permanent private label. Record the source and backup provenance for each label. Keep this record, the reviews and the output outside all repositories, release directories and web roots. Use an owner-only directory, a private terminal without transcription and restrictive file permissions.
2. Use the existing backup procedure to capture consistent snapshots of the account stores and any associated review data, including personal workspace files. Test restoration in isolation. Use a trusted, closed, self-contained SQLite version 1 snapshot for the checklist. Keep the originals and all recovery material intact. Never delete SQLite sidecars to pass a check or run the tool against a live file.
3. Use each shared store once. Repeat `--source LABEL SNAPSHOT` for other independent IRS990 stores. Labels must start with a lowercase letter or digit and can include lowercase letters, digits, underscores and hyphens, up to 64 characters. The legacy schema has no unique store identifier. Verify each label against the provenance record on every run.

Run the inventory from the project directory. The paths below are placeholders.

```sh
python -B -m access.migration --source primary /private/snapshot.sqlite3
```

The JSON report on standard output is private. Without reviews, all IRS990 members appear under `held`. Identities with only a different application's membership are omitted.

## Verify each link

Identify people by the combination of store label and legacy identity ID. Independently confirm ownership before linking a UserMgr account. Matching names or numbers across stores are insufficient. For a new account, have a UserMgr manager create it without an IRS990 grant, privately supply the one-use setup code and confirm fresh passphrase and authenticator enrollment. Never transfer the old credentials or sessions.

In UserMgr **Users**, open the verified account and confirm the UUID at the end of `/usermgr/users/<uuid>`. Confirm enrollment and enabled status. Record the legacy username exactly as inventoried to detect stale mappings. Approve the IRS990 role separately. Use a private UTF-8 JSON list like this fictional example.

```json
[
  {
    "store": "primary",
    "account": 42,
    "username": "example",
    "uuid": "412f70c7-0736-4563-8e98-23535d9c1251",
    "verified": true,
    "approved_role": "User"
  }
]
```

Omit unresolved identities or set `verified` to `false` for an unconfirmed candidate. Use `null` for a pending role decision. Run the review against all sources together.

```sh
python -B -m access.migration --source primary /private/snapshot.sqlite3 --reviews /private/reviews.json
```

- `proposals` contains only confirmed links with an enabled, permanent membership and an exact `User` or `Admin` role match. A proposal records an operator decision. It cannot prove account ownership or current UserMgr status.
- `held` records unresolved, missing, disabled, temporary or changed entries. Keep those assignments denied. Resolve temporary accounts individually without changing shared credentials.
- Ambiguous mappings, duplicate targets, unknown stores and malformed inputs stop the review with a nonzero exit and no report. Check the source records before repeating the review. Never choose the higher role to settle a conflict.

## Reconcile at the approved cutover

Coordinate a pause on grant changes, repeat the check with fresh consistent snapshots and review every difference. Check independently that each UUID still belongs to the verified person. In UserMgr assign only the proposed `irs990` roles. Preserve all other applications' selections on the same form. An IRS990 Admin role grants no UserMgr administration privileges. Compare every actual IRS990 assignment with the approved set, including retained assignments on disabled accounts. Resolve any extras and verify continued administrator access before opening the route.

Keep any shared legacy store, memberships, sessions, workspace associations and review files intact for the remaining applications. Retire the legacy IRS990 endpoints and signing keys, clear old IRS990 cookies and in-memory results, and require fresh sign-in. For a rollback, reconcile grants again before reopening the old app. Never replace shared data with a stale copy or reuse an old cookie signing key.
