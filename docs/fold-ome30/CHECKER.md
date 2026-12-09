# Update-safety checker at both arms (OME-30 fold onto F10)

Ruling (release lead, 2026-11-28): run `python scripts/check_update_safety.py --static` at the tip and at F10.
The script reads the Compose file inside its own process; nothing outside its pass/stop line is recorded here.
Filter applied to every run:

```
python3 scripts/check_update_safety.py --static [--base <sha>] 2>&1 \
  | grep -E '\b(PASS|FAIL|EXIT)\b|^update-safety: |^Update-safety checks passed' \
  | sed -E 's/^update-safety: //; s/[:=].*$//' ; echo "exit=${PIPESTATUS[0]}"
```

The checker prints neither PASS nor FAIL tokens. It prints one line: `Update-safety checks passed. Required
large-volume rehearsals: N` on success, or `update-safety: <reason>` on a stop. The filter keeps that line
up to its first `:` or `=`. The rehearsal count was taken on its own as a bare integer.

`--static` on its own stops before any check because the script requires `--base` (the PR base commit). So
each arm was also run with `--base 5b5eeb7725af90117ea67b740633e98dbeb46fb3` (F10, the base of this fold).

| Arm | Command | Filtered line | Exit |
|---|---|---|---|
| F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3` | `--static` | `PR comparison needs an explicit --base commit/ref; update .github/workflows/backend-ci.yml or your CLI invocation` | 1 |
| F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3` | `--static --base 5b5eeb77…` | `Update-safety checks passed. Required large-volume rehearsals` (rehearsals=0) | 0 |
| tip `90463738195137192ef6844b910083661aa2e9f7` | `--static` | `PR comparison needs an explicit --base commit/ref; update .github/workflows/backend-ci.yml or your CLI invocation` | 1 |
| tip `90463738195137192ef6844b910083661aa2e9f7` | `--static --base 5b5eeb77…` | `Update-safety checks passed. Required large-volume rehearsals` (rehearsals=0) | 0 |
| tip `123568bdd65fa954656313c6ac3c6e9660d91452` | `--static --base 5b5eeb77…` | `Update-safety checks passed. Required large-volume rehearsals` | 0 |

At the tip the static gate covers the OME-30 change set against F10: the Compose layout, the env generators,
ClickHouse source coverage and changed ClickHouse sources. It passes after the two signing commits
(`Classify nine PostgreSQL 0108 sources by exact digest`, `Record the OME-30 digest ruling and verification
limits`). The `--django` mode was not run here; the release PR's CI run is the second check.

`--django --base 5b5eeb77…` was also tried, in a Python 3.12 container against the local test database. It
stopped before any gate decision at both arms: F10 filtered line `CalledProcessError`, tip filtered line
`falcon_ai`, exit 1 at both. KNOWN LIMIT: the `--django` gate decision comes from the release PR's CI run.
