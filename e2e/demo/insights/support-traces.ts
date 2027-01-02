import { randomBytes, randomUUID } from 'node:crypto';
import { expect, request } from '@playwright/test';
import { E2E } from '../../lib/env';
import { sendOtlpExport, type OtlpSpan } from '../../lib/otlp';
import type { TestActor } from '../../lib/provisioning';
import { POLL, type StateProbe } from '../../lib/state-probe';

interface SessionRow {
  unit_id: string;
  user_id: string;
  time: Date;
  excerpt: string;
  content: string;
  attributes: Record<string, string>;
  metrics: { latency_ms: number; errors: number; external_session_id: string };
}

const attributes = (values: Record<string, string>) =>
  Object.entries(values).map(([key, stringValue]) => ({ key, value: { stringValue } }));

function rootSpan(row: SessionRow): OtlpSpan {
  const start = BigInt(row.time.getTime()) * 1_000_000n;
  return {
    traceId: randomUUID().replaceAll('-', ''),
    spanId: randomBytes(8).toString('hex'),
    name: 'Support conversation',
    kind: 1,
    startTimeUnixNano: String(start),
    endTimeUnixNano: String(start + BigInt(row.metrics.latency_ms) * 1_000_000n),
    attributes: attributes({
      'session.id': row.metrics.external_session_id,
      'user.id': row.user_id,
      'input.value': row.excerpt,
      'output.value': row.content.split('\nSummary: ').at(-1) ?? '',
      ...row.attributes,
    }),
    status: { code: row.metrics.errors ? 2 : 1 },
  };
}

// The report lives in PostgreSQL. Ask and Observe use the collector's
// sessions. Export one root per saved synthetic conversation rather than
// giving the second surface a different, unrelated sample.
export async function seedSourceSessions(
  actor: TestActor,
  probe: StateProbe,
  seed: { runId: string; sessions: number; projectName: string; projectId: string },
) {
  const rows = await probe.pg<SessionRow>(
    `SELECT u.unit_id, u.user_id, u.time, u.excerpt, u.content,
            u.facets->'attributes' AS attributes, u.metrics
       FROM tracer_insight_unit u JOIN tracer_insight_run r ON u.run_id=r.id
      WHERE r.id=$1 AND r.project_id=$2 AND r.organization_id=$3 AND r.workspace_id=$4
      ORDER BY u.id`,
    [seed.runId, seed.projectId, actor.organizationId, actor.workspaceId],
  );
  expect(rows).toHaveLength(seed.sessions);
  const req = await request.newContext();
  try {
    for (let i = 0; i < rows.length; i += 100) {
      await sendOtlpExport(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
      }, {
        resourceSpans: [{
          resource: { attributes: attributes({
            project_name: seed.projectName, project_type: 'observe', 'service.name': seed.projectName,
          }) },
          scopeSpans: [{
            scope: { name: 'support-demo' },
            spans: rows.slice(i, i + 100).map(rootSpan),
          }],
        }],
      });
    }
  } finally {
    await req.dispose();
  }
  await expect.poll(async () => {
    const stored = await probe.ch<{ id: string }>(
      `SELECT toString(trace_session_id) AS id FROM trace_sessions FINAL
       WHERE project_id={project:UUID} AND is_deleted=0 ORDER BY id`,
      { project: seed.projectId },
    );
    return stored.map(({ id }) => id);
  }, POLL.SPAN_VISIBLE).toEqual(rows.map((row) => row.unit_id).sort());
}
