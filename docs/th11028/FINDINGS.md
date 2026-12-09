# TH-11028 findings: how settings resolve ENV_TYPE

Question: when the process environment does not set `ENV_TYPE`, does Django settings
default it to `"local"`?

**Answer: yes, under both settings modules.** With `ENV_TYPE` absent from the process
environment, `settings.ENV_TYPE == "local"`. So `accounts.api_secrets._env_type()`
(`getattr(settings, "ENV_TYPE", os.getenv("ENV_TYPE", "local"))`) returns `"local"`
whether or not anyone chose local. Its own `os.getenv(..., "local")` default is never
reached, because settings always defines the attribute.

## Method

The settings files were not opened. Each row is a separate `python` process in the
backend image (`futureagi/future-agi-base:v1.0.6` plus `requirements.txt`), started
from a fresh checkout of `abe4cfdc` where no `.env` was generated. Each process ran:

```
DJANGO_SETTINGS_MODULE=<module> python -c "import django; django.setup();
  from django.conf import settings; print(repr(getattr(settings, 'ENV_TYPE', None)))"
```

Only `ENV_TYPE` was printed, together with whether the attribute exists. Some rows
also set a throwaway random `SECRET_KEY`, `FI_API_SECRET_PEPPER` and
`INTEGRATION_ENCRYPTION_KEY` (generated for the probe, used nowhere else, never
printed) so that settings would get past their own startup checks.

## settings module → ENV_TYPE

| settings module                                                                      | process `ENV_TYPE` | `settings.ENV_TYPE` | notes                                                                                                                                                                         |
| ------------------------------------------------------------------------------------ | ------------------ | ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tfc.settings.settings` (dev, Standalone and hosted images; `entrypoint.sh` default) | unset              | `'local'`           | starts with no secrets at all                                                                                                                                                 |
| `tfc.settings.settings`                                                              | `local`            | `'local'`           |                                                                                                                                                                               |
| `tfc.settings.settings`                                                              | `test`             | `'test'`            |                                                                                                                                                                               |
| `tfc.settings.settings`                                                              | `Local`            | `'local'`           | lower-cased                                                                                                                                                                   |
| `tfc.settings.settings`                                                              | `` (empty)         | `''`                | non-local: refuses to start without a real `SECRET_KEY`; with throwaway secrets, `''`                                                                                         |
| `tfc.settings.settings`                                                              | `production`       | `'production'`      | refuses to start without `SECRET_KEY`; with `SECRET_KEY` but no pepper, refuses: `[FATAL] FI_API_SECRET_PEPPER is unset or the published default in a non-local environment.` |
| `tfc.settings.test` (pytest, `bin/test`)                                             | unset              | `'local'`           |                                                                                                                                                                               |
| `tfc.settings.test`                                                                  | `local`            | `'local'`           |                                                                                                                                                                               |
| `tfc.settings.test`                                                                  | `test`             | `'test'`            |                                                                                                                                                                               |
| `tfc.settings.test`                                                                  | `Local`            | `'local'`           |                                                                                                                                                                               |
| `tfc.settings.test`                                                                  | `` (empty)         | `''`                | as `tfc.settings.settings`                                                                                                                                                    |
| `tfc.settings.test`                                                                  | `production`       | `'production'`      | as `tfc.settings.settings`                                                                                                                                                    |

## What this means

- `"local"` from settings is **not evidence that anyone chose local**. A process
  started without `ENV_TYPE`, such as a production migrate job whose manifest leaves
  it out, gets the same value as a deliberate local install.
- `tfc.settings.test` does **not** set `ENV_TYPE` on purpose. It passes the
  environment value through, like the base module, and fills `"local"` when it is
  absent.
- The settings-level startup guard (`[FATAL] FI_API_SECRET_PEPPER is unset ...`) also
  counts an unset `ENV_TYPE` as local. So a process with neither `ENV_TYPE` nor
  `FI_API_SECRET_PEPPER` starts, and before this fix `accounts.api_secrets` derived
  the pepper from `SECRET_KEY`. That guard lives in the settings package, which this
  change may not open or edit (see the known limits in `RESULT.md`).
- Consequence for the rule: the derive path counts `ENV_TYPE` as explicit only when
  the **process environment** sets it to `local` or `test` (case and surrounding
  spaces ignored) and settings agree. Neither settings module sets the value on
  purpose, so neither counts. A test that wants the derived pepper sets the variable
  itself (`monkeypatch.setenv("ENV_TYPE", "local")`). The test settings configure a
  pepper of their own, so the rest of the suite never needs the derive path. This
  was checked at runtime: `peppers()` resolves under `ENV_TYPE=production`, and no
  value was printed. See `accounts/api_secrets.py`, `_explicit_local_env()`.
