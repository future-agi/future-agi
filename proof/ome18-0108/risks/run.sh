#!/usr/bin/env bash
# Read-only provenance and narrowly scoped offline 0108 proof. No Django startup, DB, or product edits.
set -euo pipefail
root=/srv/fleet/work/w1
old='431d16eb^'
r8=a2f1e67e
new=397e9f15
migration=futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
svc=futureagi/agentcc/services/mcp_upstream_oauth.py
forget=futureagi/agentcc/management/commands/forget_upstream_client.py
hosted=futureagi/agentcc/hosted_migrations.py
hosted_cmd=futureagi/agentcc/management/commands/hosted_gateway_migrate.py
hosted_test=futureagi/agentcc/tests/test_hosted_migrations.py
remedy=docs/release/sql/0108_app_organization_fk_cascade.sql
sql_probe=futureagi/agentcc/tests/test_upstream_client_org_fk.py
registry=futureagi/accounts/tests/hard_erase_source_sites.py
dispatch=futureagi/accounts/tests/test_hard_erase_migrations_flow.py
source_test=futureagi/accounts/tests/test_hard_erase_sql_source.py
exclude=( ':(exclude,glob)**/tfc/settings/**' ':(exclude,glob)**/settings*.py' ':(exclude,glob)**/.env*' ':(exclude,glob)**/values*.yaml' ':(exclude,glob)**/*[kK][eE][yY]*' ':(exclude,glob)**/*[sS][eE][cC][rR][eE][tT]*' ':(exclude,glob)**/ee/**' ':(exclude,glob)**/openapi.py' )
g() { git -C "$root" "$@"; }
lines() { g show "$1:$2" | nl -ba | sed -n "$3"; }
status() {
    local rc=0
    "$@" || rc=$?
    echo "exit=$rc"
}
BASH_XTRACEFD=1
set -x
case "${1:-}" in
old)
    date -u
    for rev in "$old" "$r8" "$new" afc00c66 b8117ee6 8400ed78; do
        status g rev-parse --verify --quiet "$rev^{commit}"
    done
    g show -s --format='%h %s' 431d16eb afc00c66
    status g cat-file -e "$old:$migration"
    status g cat-file -e "$r8:$migration"
    sed -n '14,34p;47,62p' /srv/fleet/inputs/o18decl/MIG0108-OLDCODE-SAFETY-ROW.md
    g grep -n -E 'AgentccMCPUpstreamClient|agentcc_mcp_upstream_client' "$old" -- . "${exclude[@]}" ':(exclude,glob)**/tests/**'
    g grep -n -F 'AGENTCC_MCP_CONNECT_CALLBACK_URL' "$old" "$r8" "$new" -- "$svc"
    lines "$old" "$svc" '116,118p;243,266p;846,875p;982,1027p'
    lines "$old" futureagi/agentcc/models/mcp_upstream_oauth.py '131,151p'
    "$root/futureagi/.venv/bin/python" -I -B - <<'PY'
from importlib.util import find_spec
from pathlib import Path
p = Path(next(iter(find_spec('django').submodule_search_locations))) / 'db/models/query.py'
lines = p.read_text().splitlines()
start = next(i for i, line in enumerate(lines) if line.startswith('    def first(self):'))
for index in range(start, start + 10):
    print(f'{p}:{index+1}: {lines[index]}')
PY
    lines "$old" "$forget" '18,48p'
    lines "$new" "$forget" '32,89p'
    g diff "$r8" "$new" -- "$forget"
    for rev in "$r8" "$new"; do
        lines "$rev" "$svc" '130,143p;284,292p;323,333p;393,410p;1009,1026p;1377,1387p;1487,1533p'
    done
    lines "$new" futureagi/agentcc/views/hosted_connect.py '916,932p'
    lines "$new" futureagi/agentcc/views/mcp_connect.py '387,406p'
    lines "$new" futureagi/tfc/urls.py '108,117p'
    lines "$new" futureagi/agentcc/urls_mcp_connect.py '27,40p'
    ;;
reverse-hosted)
    g rev-parse "431d16eb:$migration" "$new:$migration"
    lines 431d16eb "$migration" '1,90p'
    lines "$new" "$migration" '46,95p'
    g diff "$r8" "$new" -- "$hosted" "$hosted_test"
    for rev in "$old" "$r8" "$new"; do
        lines "$rev" "$hosted" '29,79p'
    done
    lines "$new" "$hosted_test" '20,31p;127,175p;198,213p'
    lines "$old" "$hosted_cmd" '211,237p;261,274p'
    lines "$new" "$hosted_cmd" '116,171p;211,237p;261,301p'
    status g grep -n -F '0108_mcp_upstream_client_per_app' "$old" -- futureagi/tfc/migration_bridge.py futureagi/agentcc/migrations
    ;;
source-sql)
    g show -s --format='%h %B' b026a77a 397e9f15
    g diff b026a77a^ b026a77a -- "$registry" "$source_test"
    g diff 657e35f3^ "$new" -- "$registry" "$dispatch" "$source_test"
    lines "$new" "$registry" '641,656p'
    lines "$new" "$migration" '4,43p;68,71p'
    lines "$new" "$sql_probe" '24,59p;75,106p;109,165p'
    lines "$new" "$dispatch" '1,5p;112,144p;278,330p'
    lines "$new" "$source_test" '462,509p;561,580p;636,676p;700,726p;771,775p'
    lines "$new" futureagi/accounts/tests/hard_erase_source_files.py '22,60p'
    lines "$new" futureagi/mcp_server/tests/test_database_probe.py '20,38p;41,63p'
    g rev-parse HEAD
    g diff "$new" -- "$registry"
    nl -ba "$root/$remedy"
    "$root/futureagi/.venv/bin/python" -I -B - <<'PY'
import ast, hashlib, runpy, subprocess, sys
from pathlib import Path
root = Path('/srv/fleet/work/w1')
sys.path.insert(0, str(root / 'futureagi'))
# Use the actual classifier and executor-dispatch checks but not the whole-tree
# discovery: the lane's filename exclusions are stricter than the product test's.
ns = runpy.run_path(str(root / 'futureagi/accounts/tests/test_hard_erase_sql_source.py'))['classifications'].__globals__
migration = 'futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py'
probe = 'futureagi/agentcc/tests/test_upstream_client_org_fk.py'
dispatch = 'futureagi/accounts/tests/test_hard_erase_migrations_flow.py'
remedy = 'docs/release/sql/0108_app_organization_fk_cascade.sql'
models = ['futureagi/agentcc/models/mcp_upstream_oauth.py', 'futureagi/accounts/models/organization.py']
files = [migration, probe, dispatch, *models]
registry_path = 'futureagi/accounts/tests/hard_erase_source_sites.py'
working_registry = ns['SOURCE_SITES']
release_tree = ast.parse(subprocess.check_output(['git', '-C', str(root), 'show', f'397e9f15:{registry_path}'], text=True))
release_registry = ast.literal_eval(next(n.value for n in release_tree.body if isinstance(n, ast.Assign)))
for label, scope, registry in [
    ('397e9f15 registry and product/test scopes', files, release_registry),
    ('397e9f15 registry with the operator artifact added', [*files, remedy], release_registry),
    ('working registry with the operator artifact added', [*files, remedy], working_registry),
]:
    ns['tracked_sources'] = lambda: [(name, root / name) for name in scope]
    ns['SOURCE_SITES'] = registry
    print('Scoped census inputs:', label, *scope, sep='\n  ')
    for row in ns['classifications']():
        print(row)
ns['SOURCE_SITES'] = release_registry
assert migration in ns['qualified_migration_routes']()
print('Both rendered variants reached the mock driver only from executor dispatch; direct execute/executemany refused before driver.')
tables, protected, model_names = ns['model_census'](ns['tracked_sources']())
for path in [migration, probe]:
    tree = ast.parse((root / path).read_text())
    for line, sql in ns['strings'](tree, path):
        fn = ns['_function'](tree, line)
        key = (path, fn.name if fn else '<module>', hashlib.sha256(sql.encode()).hexdigest())
        entry = ns['SOURCE_SITES'].get(key)
        if entry or sql.lstrip().startswith('SELECT'):
            print(key, 'registry=' + (entry[0] if entry else 'none'),
                  'classifier=' + ns['classify'](path, line, sql, tree, protected, model_names)[0])
PY
    ;;
install)
    lines "$new" bin/update '1,15p;44,62p'
    lines "$new" deploy/update/README.md '129,181p;229,238p;710,725p'
    lines "$new" deploy/update/apply.py '1320,1353p;1646,1669p;1792,1807p;2848,2852p'
    lines "$new" deploy/update/plan.py '1321,1341p'
    lines "$new" deploy/README.md '106,125p;626,640p;699,715p'
    lines "$new" deploy/docker-compose.production.yml '53,61p'
    lines "$new" docker-compose.distributed.dev.yml '313,333p'
    lines "$new" futureagi/entrypoint.sh '223,231p;297,338p;389,395p'
    lines "$new" deploy/standalone/bin/bootstrap.py '670,715p;757,767p'
    lines "$new" futureagi/tfc/management/commands/bootstrap_install.py '229,244p'
    lines "$new" deploy/helm/futureagi/templates/hosted-migration-job.yaml '1,7p;27,42p'
    lines "$new" deploy/docker-compose.hosted.yml '1,12p'
    lines "$new" deploy/update/UPDATE_SAFETY.md '27,29p'
    lines "$new" "$hosted_cmd" '263,288p'
    g log -1 --format='%h %s' -- "$remedy"
    g diff --name-only "$new" HEAD -- "$remedy" bin/update deploy/update futureagi/entrypoint.sh deploy/standalone/bin/bootstrap.py "$hosted_cmd"
    status g grep -n -F '0108_app_organization_fk_cascade.sql' HEAD -- bin deploy futureagi "${exclude[@]}"
    status g grep -n -F 'docs/release/sql' HEAD -- bin deploy futureagi/entrypoint.sh "$hosted_cmd" "${exclude[@]}"
    ;;
*) printf 'usage: %s old|reverse-hosted|source-sql|install\n' "$0" >&2; exit 2 ;;
esac
