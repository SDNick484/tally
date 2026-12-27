# Rules for working on tally

Flask and SQLite service that polls Anthropic's cost API and shows spend per app.
README.md says what it does; this file says how to change it.

## This repository is public

Nothing that identifies a person, a household, a network, or an account goes into
any tracked file, commit message, branch name, issue, or pull request:

- No personal names. Use Alex and Sam. The author's name appears in `LICENSE` and
  the author field of `pyproject.toml` only.
- No real hostnames, LAN addresses, or email addresses. Use `example.com`,
  `alex@example.com`, and 192.0.2.0/24. The
  whole RFC 1918 blocks in the `LAN_CIDRS` default are the one exception.
- No keys, tokens, key IDs, audience tags, or real spend figures. Made-up key IDs
  look like `apikey_test_alpha`.

Read the staged diff for these before every commit.

## The gate

All of it passes before a commit. CI runs the same on the oldest and the newest
supported Python.

```sh
ruff check .
ruff format --check .
pytest
shellcheck installer/*.sh deploy/*.sh deploy/tally.initd
installer/build.sh && git diff --exit-code dist/
```

Run the tools from `.venv/bin`. `PYTHON=.venv/bin/python installer/build.sh` picks
the interpreter for the build. Tests never use the network: `tests/conftest.py`
has a stub of the Admin API on loopback, and blocks everything else.

## Hard rules

- **`tally/admin_api.py` has three public functions, all `GET`**: `list_api_keys`,
  `cost_rows`, and `cost_breakdown_rows`. The Admin key can manage the whole organization. Do not add a
  function that writes, or one that takes a path or a method, and do not use the
  key in any other module.
- **The Admin key never appears** in a log line, an exception, a response, a
  database row, or a process's argument list.
- **`dist/setup-tally.sh` is generated.** Never edit it. Change the sources, run
  `installer/build.sh`, and commit the result. The build must give the same bytes
  everywhere, so the embedded tar stays uncompressed with fixed metadata.
- **Money is integer micro-USD.** Parse with `Decimal`; no floats in storage or
  sums.
- **Dependencies** are the standard library, Flask, gunicorn, PyJWT, and
  cryptography, because the host installs them from Alpine packages. Code has to
  run on Python 3.12.
- **Alpine and OpenRC only.** No systemd units and no steps for other
  distributions. Docs use `vim` in any command that opens an editor.
- **The installer never changes** an existing setting's value or the database.
- A cost response without `data_refreshed_at` carries no information. It must not
  delete stored rows.

## What changes together

- **A setting**: a field and a line in `Settings.from_env`, a line in
  `settings_table` in `installer/setup-head.sh` (same order), and a row in the
  README's settings table. A test compares the three.
- **A file under `tally/`**: a line in `PAYLOAD_FILES` in `installer/build.sh`. A
  test compares the two.
- **An Alpine package**: the `apk add` line in `installer/setup-head.sh` and
  `apk_packages` in `deploy/app.toml`. A test compares the two.
- **`deploy/`, the installer, or a path on the host**: run `deploy/rehearse.sh`. CI
  runs it too, and ha-deploy deploys every green merge to `main`.
- **The schema**: a new entry at the end of `MIGRATIONS` in `tally/db.py`. Never
  edit one that has shipped.
- **Any change to the app or the installer**: tests, README.md, and a rebuilt
  `dist/`.

README, commit, and pull request text uses the Oxford comma, and no en or em
dashes.
