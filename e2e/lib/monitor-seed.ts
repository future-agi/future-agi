import { runDocker } from './docker-command';
import { resolveBackendContainer } from './simulate-seed';

/**
 * Clears one monitor's project through the platform's own model, inside the
 * selected stack's backend container.
 *
 * tracer_useralertmonitor.project_id is nullable and rows without a project
 * exist, but the monitor API requires one, so a flow cannot create such a row
 * through it. The probe is read-only, so the flow creates the monitor through
 * the API and then unlinks it here. Scoped to the actor's organization; the
 * caller asserts the returned row count.
 */
const UNLINK = `
import json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from tracer.models.monitor import UserAlertMonitor
args = json.loads(os.environ["SEED_ARGS"])
updated = UserAlertMonitor.no_workspace_objects.filter(
    id=args["monitorId"], organization_id=args["organizationId"]
).update(project=None)
print(json.dumps({"updated": updated}))
`;

/** Sets the monitor's project to NULL; returns the number of rows updated. */
export function unlinkMonitorProject(opts: { monitorId: string; organizationId: string }): number {
  const container = resolveBackendContainer();
  const stdout = runDocker(`Unlink monitor project in ${container}`, ['exec', '-e', `SEED_ARGS=${JSON.stringify(opts)}`,
    container, 'sh', '-c', `cd /app/backend && PYTHONPATH=/app/backend python -c '${UNLINK}'`,
  ]);
  return (JSON.parse(stdout.trim().split('\n').pop() ?? '') as { updated: number }).updated;
}
