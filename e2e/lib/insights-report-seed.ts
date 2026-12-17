import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from './simulate-seed';

/**
 * Seeds a completed Insights report: an Observe project, a saved report on it
 * and one completed run whose result carries the categories and the summary
 * given here, in the caller's organization and workspace.
 *
 * A run is completed only by the Insights pipeline, whose stages call models
 * the stack has no token for, so every run started in the stack ends failed
 * (OBS-E2E-063). No API writes a completed run either. So, as
 * `lib/saved-agent-seed.ts` does, this creates the rows through the Django ORM
 * inside the backend container, with the field set
 * `futureagi/tracer/tests/test_insights_api.py` uses for a completed run. The
 * result is the shape `ee/agenthub/insights/report.py` writes (`categories`
 * with `level` and `stats`, `summary.findings`, `summary.verification`).
 */
export interface InsightsReportSeed {
  projectId: string;
  projectName: string;
  configId: string;
  runId: string;
}

const SEED_SCRIPT = `
import json
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.project import Project


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    name = os.environ["SEED_PROJECT_NAME"]
    question = os.environ["SEED_QUESTION"]
    result = json.loads(os.environ["SEED_RESULT"])
    project = Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    config = InsightConfig.objects.create(
        project=project,
        organization=organization,
        workspace=workspace,
        name=question,
        unit="sessions",
        lens="failures",
        question=question,
    )
    now = timezone.now()
    count = result["totals"]["count"]
    run = InsightRun.objects.create(
        config=config,
        project=project,
        organization=organization,
        workspace=workspace,
        unit="sessions",
        status="completed",
        stage="done",
        settings={"lens": "failures", "name": question, "question": question},
        population_size=count,
        sample_size=count,
        analysed_count=count,
        result=result,
        started_at=now,
        finished_at=now,
    )
    print(json.dumps({
        "projectId": str(project.id),
        "projectName": name,
        "configId": str(config.id),
        "runId": str(run.id),
    }))


main()
`;

export function seedCompletedInsightsReport(opts: {
  organizationId: string;
  workspaceId: string;
  projectName: string;
  question: string;
  result: Record<string, unknown>;
}): InsightsReportSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-insights-report-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `insights-report-seed-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId,
      SEED_PROJECT_NAME: opts.projectName,
      SEED_QUESTION: opts.question,
      SEED_RESULT: JSON.stringify(opts.result),
    }) as InsightsReportSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
