import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { sendTrace } from '../../lib/otlp';
import { resolveBackendContainer } from '../../lib/simulate-seed';
import { skillDigest } from '../../lib/skills-consumption';
import type { SkillFile } from '../../lib/skills-consumption';
import { POLL } from '../../lib/state-probe';

// model_hub/urls_skills_hub.py (labels, rollback, receipts) and urls_skills_hub_v11.py (label-protection).
const SKILLS = '/model-hub/skills/';
// tfc/temporal/schedules/model_hub.py: interval 900 s, epoch-aligned (ScheduleConfig has no offset or jitter).
const SCHEDULE = 'record-skill-label-consequences';
const SCHEDULE_INTERVAL_MS = 900_000;
// A pass takes its clock when its activity starts and reads only moves written by then
// (consequences.due_moves), so how long a pass runs does not matter; when it starts does. A pass that
// reads the move before the v2 traces are readable records "watching" and parks the move for an hour
// (consequences.OPEN_RECHECK), and no trigger can undo that. So the move and the v2 traces run inside one
// gap between 900 s slots. They start at least SLOT_SETTLE_MS after a slot, which covers a scheduled pass
// that starts up to 120 s after its slot. Each side's sends and reads must finish within SEED_BUDGET_MS,
// and the v2 side's deadline must still leave SLOT_GUARD_MS before the next slot, so the gap must have
// SEED_BUDGET_MS + SLOT_GUARD_MS = 95 s left when it starts. A pass whose start lags its slot by more than
// SLOT_SETTLE_MS is not prevented; the consequence row shows it (moveState). If that pass parked the move
// or recorded another outcome, the flow stops with the row's state; if it read the move once the v2 traces
// were readable and recorded the expected regression, the flow accepts it.
const SLOT_SETTLE_MS = 120_000;
const SEED_BUDGET_MS = 90_000;
const SLOT_GUARD_MS = 5_000;
// Span reads skip spans that started before the test, less this allowance for clock skew.
const SPAN_CLOCK_SKEW_MS = 60_000;
// runtime_usage.MIN_TRACES: an agent below it on either side adds no change, so no early outcome.
const TRACES_PER_SIDE = 30;
// Each attempt starts the schedule once, then only reads the move's consequence row. The schedule skips a
// trigger while a pass is running (overlap SKIP; a pass lasts at most its 120 s activity limit). One pass
// examines at most 20 due moves, oldest first. A second attempt therefore follows a first one that
// recorded nothing.
const TRIGGER_ATTEMPTS = 2;
const TRIGGER_EXEC_MS = 60_000;
const ATTEMPT_MS = 125_000;
const ATTEMPT_POLL_MS = 2_000;

type Envelope<T> = { status: boolean; result: T };
type Version = { id: string; number: number; digest: string };
type Published = { skill: { id: string }; version: Version };
type Protection = { protected_label_names: string[]; release_revision: number };
type Label = { name: string; version: number; version_id: string; is_protected: boolean; release_revision: number };
type Consequence = {
  outcome: string; verdict: string; window_hours: number; window_complete: boolean;
  trigger: { metric: string; agents: number } | null;
  evidence: { before_traces: number; after_traces: number; agents: number; truncated: boolean };
  evaluated_at: string;
};
type LabelEvent = {
  event_id: string; from_version: number | null; to_version: number; note: string; created_at: string;
  consequence: Consequence | null;
};
type Side = { version: number; version_id: string; digest: string };
type Preview = {
  event_id: string; label: string; is_protected: boolean; path: string; from: Side; to: Side;
  expected_version: number; release_revision: number; consequence: Consequence | null;
  can_rollback: boolean; reason: string | null; release: unknown;
};
type Rolled = { path: string; label: Label; event_id: string };
type Refusal = { code: string; detail?: Record<string, unknown> };
type Root = { project_id: string; trace_id: string; root_status: string };
type ConsequenceRow = {
  event_id: string; outcome: string | null; verdict: string; window_complete: boolean;
  trigger: unknown; evidence: unknown; attempts: number; due_at_move: boolean; closed: boolean; evaluated: boolean;
};
type EventRow = { id: string; from_version: number | null; to_version: number; actor_id: string; note: string };
// `parked` uses the database clock: no outcome, and not due again until a later time (or never).
type MoveState = {
  outcome: string | null; verdict: string; attempts: number; last_error_code: string;
  next_attempt_at: string | null; updated_at: string; parked: boolean;
};
const phase = (state: MoveState | undefined) =>
  !state ? 'missing' : state.outcome !== null ? 'settled' : state.parked ? 'parked' : 'due';
const sleep = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

test('SKILLS-E2E-154: roll production back after its recorded regression; a repeat rollback and a viewer are refused', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-154', area: 'skills',
    userGoal: 'A workspace owner moves production to a new skill version, sees the regression the product recorded for that move, and moves the label back in one step; a second rollback of the same move and a workspace viewer are refused with typed errors',
    steps: [
      'publish v1 with production, turn production protection off and push v2 through the public Skills API as the owner',
      'send 30 OTLP traces from one agent whose skill.load spans load v1 and whose roots succeed',
      'move production from v1 to v2 with a note, then send 30 traces from the same agent loading v2 whose roots fail',
      'trigger the registered record-skill-label-consequences schedule at most twice, reading only the move\'s consequence row until a pass settles it (no trigger if a scheduled pass has already recorded the regression), then read the move in label history',
      'open the rollback preview as the owner and as a workspace viewer, and send the viewer\'s rollback',
      'roll production back with an operation key, then read the label, resolve the skill and read the rollback receipt',
      'send the same rollback again under a new operation key',
    ],
    backendChecks: [
      'the project ingestion created is in the owner\'s workspace, and ClickHouse holds exactly the 30 seeded traces per version, with OK roots before the move and ERROR roots after it',
      'label history lists the v1→v2 move with a null consequence right after the move; once the v2 traces are readable and before any trigger, the skill\'s one consequence row is still as the move enrolled it (due at the move, no attempts, no outcome) unless a scheduled pass has already recorded regressed, and a row parked or settled with another outcome fails the flow with its state',
      'the scheduled job records regressed / worse_so_far on failed requests for 1 agent from 30 traces on each side; label history, the rollback preview and Postgres hold that same consequence',
      'the viewer\'s preview reports permission_denied, and its rollback is a 403 permission_denied that writes no label event',
      'the rollback writes one v2→v1 event by the owner with its note; labels, resolve and the Postgres pointer serve v1 again, and one label_rollback receipt binds the key to both events',
      'a second rollback of the same move is a 409 rollback_stale naming the current version and release revision, and writes no event or receipt',
    ],
  }),
}, async ({ scopeActors, request, scopeProbe: probe }, testInfo) => {
  // Taken once, when the test starts: the lower bound on start_time for every span read below.
  const spansFrom = Date.now() - SPAN_CLOCK_SKEW_MS;
  // Fixture setup 60 s + v1 seed ≤ 90 s + wait for a slot gap ≤ 95 + 120 = 215 s + v2 seed ≤ 90 s
  // + schedule step ≤ 2 × (60 + 125) + 30 = 400 s + API steps 60 s = 915 s, plus margin.
  test.setTimeout(960_000);
  const owner = scopeActors.ownerA;
  const viewer = scopeActors.viewer;
  // Owner A's org key pair: the credentials the agent's telemetry is sent with.
  const keys = scopeActors.owners[0];
  const name = `e2e-rollback-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `${name}-app`;
  const agent = `${name}-support-agent`;
  const moveNote = `${name}: widen refund exceptions`;
  const rollbackNote = `${name}: failed requests rose after v2`;
  const files = (rule: string): SkillFile[] => [{ path: 'SKILL.md', content:
    `---\nname: ${name}\ndescription: Use when a customer asks whether a refund exception applies.\n---\n${rule}\n` }];
  const v1Files = files('Synthetic policy only. Approve refund exceptions up to 25 units.');
  const v2Files = files('Synthetic policy only. Approve refund exceptions up to 250 units.');
  const read = async <T>(path: string, params?: Record<string, string | number>): Promise<T> => {
    const body = await owner.api.get<Envelope<T>>(path, params);
    expect(body.status).toBe(true);
    return body.result;
  };
  const observed: Record<string, unknown> = {
    name, projectName, agent, organizationId: owner.organizationId, workspaceId: owner.workspaceId,
  };
  let id = '';
  let moveEventId = '';
  let completed = false;

  // Each send may retry for up to 30 s, so the side as a whole is bounded by the caller's deadline.
  const seed = async (version: Version, failing: boolean, deadline: number): Promise<string[]> => {
    const traceIds: string[] = [];
    for (let index = 0; index < TRACES_PER_SIDE; index++) {
      if (Date.now() >= deadline) {
        throw new Error(`only ${index} of ${TRACES_PER_SIDE} v${version.number} traces were sent within the `
          + `${SEED_BUDGET_MS} ms seed deadline`);
      }
      const { traceId } = await sendTrace(request, {
        collectorUrl: E2E.collectorUrl, apiKey: keys.apiKey, secretKey: keys.secretKey, projectName,
        rootName: 'support.turn',
        rootStatus: failing ? { code: 2, message: 'synthetic refund lookup failed' } : { code: 1 },
        childName: 'skill.load',
        // The skill.load identity an instrumented agent reports (fi-collector testdata/skill_reads.json),
        // with the catalogue's own skill id, version id and digest.
        childAttributes: {
          'fi.span.kind': 'TOOL', 'gen_ai.agent.name': agent, 'fi.skill.id': id, 'fi.skill.name': name,
          'fi.skill.version_id': version.id, 'fi.skill.version': version.number, 'fi.skill.digest': version.digest,
          'fi.skill.requested_label': 'production',
        },
      });
      traceIds.push(traceId);
    }
    return traceIds.sort();
  };
  // The live root span of every trace with a live skill.load child that loaded this version for this
  // agent. Both reads use FINAL, so each span is its latest revision, and both drop a deleted winner with
  // is_deleted = 0. Children are matched to roots on project and trace. Both reads skip spans that started
  // before spansFrom, so FINAL does not scan the whole spans table (start_time is in its partition key).
  const roots = (version: Version) => probe.ch<Root>(`
    SELECT project_id, trace_id, status AS root_status
    FROM spans FINAL
    WHERE is_deleted = 0 AND ifNull(parent_span_id, '') = ''
      AND start_time >= fromUnixTimestamp64Milli({spans_from:Int64})
      AND (project_id, trace_id) IN (
        SELECT project_id, trace_id FROM spans FINAL
        WHERE is_deleted = 0 AND name = 'skill.load'
          AND start_time >= fromUnixTimestamp64Milli({spans_from:Int64})
          AND attrs_string['fi.skill.version_id'] = {v:String}
          AND attrs_string['gen_ai.agent.name'] = {a:String})
    ORDER BY trace_id`, { v: version.id, a: agent, spans_from: spansFrom });
  const readable = async (version: Version, traceIds: string[], status: 'OK' | 'ERROR',
    deadline: number): Promise<string[]> => {
    const late = `the v${version.number} traces were not readable within the ${SEED_BUDGET_MS} ms seed deadline`;
    expect(deadline - Date.now(), late).toBeGreaterThan(0);
    await expect.poll(async () => (await roots(version)).length, {
      intervals: [...POLL.SPAN_VISIBLE.intervals], message: late,
      timeout: Math.min(POLL.SPAN_VISIBLE.timeout, deadline - Date.now()),
    }).toBe(TRACES_PER_SIDE);
    const rows = await roots(version);
    expect(deadline - Date.now(), late).toBeGreaterThan(0);
    expect(rows.map(row => row.trace_id).sort()).toEqual(traceIds);
    expect([...new Set(rows.map(row => row.root_status))]).toEqual([status]);
    return [...new Set(rows.map(row => row.project_id))];
  };
  // Returns a time at least SLOT_SETTLE_MS after the last slot with SEED_BUDGET_MS + SLOT_GUARD_MS left
  // before the next, so a deadline SEED_BUDGET_MS after it ends at least SLOT_GUARD_MS before that slot.
  // Inside the settle margin it waits out the margin, and too near the next slot it waits past that slot's.
  // The time it returns is the one it checked.
  const betweenSlots = async (): Promise<number> => {
    for (;;) {
      const now = Date.now();
      const since = now % SCHEDULE_INTERVAL_MS;
      if (since >= SLOT_SETTLE_MS && SCHEDULE_INTERVAL_MS - since >= SEED_BUDGET_MS + SLOT_GUARD_MS) return now;
      await sleep((since < SLOT_SETTLE_MS ? 0 : SCHEDULE_INTERVAL_MS) + SLOT_SETTLE_MS - since);
    }
  };
  const history = async () =>
    (await read<{ results: LabelEvent[] }>(`${SKILLS}${id}/labels/history/`, { label: 'production' })).results;
  const consequences = () => probe.pg<ConsequenceRow>(`
    SELECT c.label_event_id::text AS event_id, c.outcome, c.verdict, c.window_complete, c.trigger, c.evidence,
           c.attempts, c.next_attempt_at IS NOT DISTINCT FROM e.created_at AS due_at_move,
           c.next_attempt_at IS NULL AS closed, c.evaluated_at IS NOT NULL AS evaluated
    FROM model_hub_hubskilllabelconsequence c JOIN model_hub_hubskilllabelevent e ON e.id = c.label_event_id
    WHERE e.skill_id = $1 ORDER BY e.created_at`, [id]);
  // The move's row as the job leaves it. A watching read parks it for an hour. A failed read parks it
  // for 15 min, doubling up to the 6 h ceiling, which applies from the 6th failure (15 min × 2^5 = 8 h).
  // This flow never makes a read fail, so it cannot observe the 6 h ceiling or the exponent cap of 10;
  // model_hub/tests/skills_hub/test_label_consequences.py pins both.
  const moveState = async () => (await probe.pg<MoveState>(`
    SELECT outcome, verdict, attempts, last_error_code, next_attempt_at::text AS next_attempt_at,
           updated_at::text AS updated_at,
           outcome IS NULL AND (abandoned_at IS NOT NULL OR next_attempt_at IS NULL OR next_attempt_at > now())
             AS parked
    FROM model_hub_hubskilllabelconsequence WHERE label_event_id = $1`, [moveEventId]))[0];
  const moveMessage = (state: MoveState | undefined, due: string) => {
    if (!state) return 'the v1→v2 move has no consequence row';
    const row = `(verdict "${state.verdict}", attempts ${state.attempts}, error "${state.last_error_code}", `
      + `next attempt ${state.next_attempt_at}, row updated ${state.updated_at})`;
    if (state.outcome !== null) return `${SCHEDULE} had already recorded ${state.outcome} for the v1→v2 move ${row}`;
    if (state.parked) {
      return `${SCHEDULE} read the v1→v2 move without an outcome and parked it ${row}; `
        + 'no trigger can settle it before its next attempt';
    }
    return `${due} ${row}`;
  };
  const events = () => probe.pg<EventRow>(
    'SELECT id::text, from_version, to_version, actor_id::text, note FROM model_hub_hubskilllabelevent WHERE skill_id = $1 AND label = $2 ORDER BY created_at',
    [id, 'production']);
  const operations = () => probe.pg<{ principal_key: string; key: string; result_id: string; response: unknown }>(
    'SELECT principal_key, idempotency_key::text AS key, result_resource_id::text AS result_id, response FROM model_hub_hubskillcontextoperation WHERE organization_id = $1 AND workspace_id = $2 AND operation = $3',
    [owner.organizationId, owner.workspaceId, 'label_rollback']);

  try {
    // PushRequest and ProtectionRequest: the owner's release set-up, as the CLI and the label settings send them.
    const first = (await owner.api.post<Envelope<Published>>(`${SKILLS}publish/`, {
      files: v1Files, labels: ['production'], expected_release_revision: 0, acknowledge_warnings: true,
    })).result;
    id = first.skill.id;
    const v1 = first.version;
    expect([v1.number, v1.digest]).toEqual([1, skillDigest(v1Files)]);
    const protection = await read<Protection>(`${SKILLS}${id}/label-protection/`);
    // models/skills_hub.py default_protected_labels(): a new skill protects production.
    expect(protection.protected_label_names).toEqual(['production']);
    const unprotected = (await owner.api.put<Envelope<Protection>>(`${SKILLS}${id}/label-protection/`, {
      protected_label_names: [], expected_release_revision: protection.release_revision,
    })).result;
    expect(unprotected.protected_label_names).toEqual([]);
    const v2 = (await owner.api.post<Envelope<Published>>(`${SKILLS}publish/`, {
      files: v2Files, labels: [], acknowledge_warnings: true, expected_head_version: 1, expected_head_digest: v1.digest,
    })).result.version;
    expect([v2.number, v2.digest]).toEqual([2, skillDigest(v2Files)]);
    expect((await read<Label[]>(`${SKILLS}${id}/labels/`)).map(label => [label.name, label.version]))
      .toEqual([['production', 1]]);
    Object.assign(observed, { skillId: id, v1, v2 });

    const v1Deadline = Date.now() + SEED_BUDGET_MS;
    const v1Traces = await seed(v1, false, v1Deadline);
    const [projectId, ...otherProjects] = await readable(v1, v1Traces, 'OK', v1Deadline);
    expect(otherProjects).toEqual([]);
    // The job reads the projects of the skill's own workspace only.
    expect(await probe.pg('SELECT workspace_id::text FROM tracer_project WHERE id = $1 AND organization_id = $2',
      [projectId, owner.organizationId])).toEqual([{ workspace_id: owner.workspaceId }]);
    Object.assign(observed, { projectId, v1Traces });

    const revision = (await read<{ release_revision: number }>(`${SKILLS}${id}/`)).release_revision;
    // The move and the v2 traces fit in one gap between slots, under one deadline that ends at least
    // SLOT_GUARD_MS before the next slot. Past it the flow stops rather than leave the move for a pass to
    // read too early.
    const windowStart = await betweenSlots();
    const v2Deadline = windowStart + SEED_BUDGET_MS;
    observed.moveWindow = { start: new Date(windowStart).toISOString(), deadline: new Date(v2Deadline).toISOString() };
    // SetLabelRequest, as the Move dialog sends an untested move.
    const moved = (await owner.api.put<Envelope<Label>>(`${SKILLS}${id}/labels/production/`, {
      version: 2, expected_version: 1, expected_release_revision: revision, expected_digest: v2.digest,
      note: moveNote, require_note_without_evidence: true,
    })).result;
    expect([moved.name, moved.version, moved.version_id, moved.is_protected]).toEqual(['production', 2, v2.id, false]);
    const [move] = await history();
    expect([move.from_version, move.to_version, move.note, move.consequence]).toEqual([1, 2, moveNote, null]);
    moveEventId = move.event_id;
    // The after window starts at the move: every v2 trace must start after it, at millisecond precision.
    await expect.poll(() => Date.now() > Date.parse(move.created_at) + 1, { timeout: 5_000 }).toBe(true);
    const v2Traces = await seed(v2, true, v2Deadline);
    expect(await readable(v2, v2Traces, 'ERROR', v2Deadline)).toEqual([projectId]);
    Object.assign(observed, { moveEventId: move.event_id, movedAt: move.created_at, v2Traces });
    // A scheduled pass that read the move once the v2 traces were readable may already have recorded the
    // expected regression; then no trigger is needed, and the checks after the schedule step verify it in
    // full. Otherwise no pass has read the move yet: its row is still exactly as the move enrolled it. A row
    // settled with any other outcome, or parked, fails here with its state.
    const enrolled = await moveState();
    if (enrolled?.outcome !== 'regressed') {
      expect(phase(enrolled), moveMessage(enrolled, 'the v1→v2 move is due')).toBe('due');
      expect(await consequences()).toEqual([{
        event_id: move.event_id, outcome: null, verdict: '', window_complete: false, trigger: null, evidence: {},
        attempts: 0, due_at_move: true, closed: false, evaluated: false,
      }]);
    }

    // Distributed `backend` or Standalone `app`, resolved from the stack E2E_PG_URL points at. The operator
    // command asks Temporal to start the registered schedule now; the worker runs the real activity. Like
    // `./bin/dev manage`, the exec sets NO_STARTUP_DB_MUTATIONS=false for this one local command only: the
    // container's own processes keep startup mutation-free, and Django refuses the command without it.
    const container = resolveBackendContainer();
    let triggers = 0;
    let state = enrolled;
    await test.step('Run the registered consequence schedule until the move settles', async () => {
      for (let attempt = 0; attempt < TRIGGER_ATTEMPTS && phase(state) === 'due'; attempt++) {
        try {
          execFileSync('docker', ['exec', '-e', 'NO_STARTUP_DB_MUTATIONS=false', container, 'sh', '-c',
            `cd /app/backend && python manage.py register_temporal_schedules --trigger ${SCHEDULE}`],
          { encoding: 'utf8', timeout: TRIGGER_EXEC_MS });
        } catch (error) {
          // Rethrown with the move's row as it stands now (the last read if this one fails), chained as cause.
          const current = await moveState().catch(() => state);
          const failure = error instanceof Error ? error.message : String(error);
          throw new Error(`${SCHEDULE} trigger ${attempt + 1} of ${TRIGGER_ATTEMPTS} failed: ${failure}\n`
            + moveMessage(current, 'the v1→v2 move is still due'), { cause: error });
        }
        triggers += 1;
        // Read-only until the row leaves "due": settled, or parked (which no later trigger can undo).
        const until = Date.now() + ATTEMPT_MS;
        do {
          await sleep(ATTEMPT_POLL_MS);
          state = await moveState();
        } while (phase(state) === 'due' && Date.now() < until);
      }
      expect(phase(state), moveMessage(state,
        `${SCHEDULE} recorded no outcome for the v1→v2 move after ${triggers} triggers`)).toBe('settled');
    }, { timeout: TRIGGER_ATTEMPTS * (TRIGGER_EXEC_MS + ATTEMPT_MS) + 30_000 });
    Object.assign(observed, { scheduleTriggers: triggers, moveState: state });
    const expected = {
      outcome: 'regressed', verdict: 'worse_so_far', window_hours: 24, window_complete: false,
      trigger: { metric: 'failed_requests', agents: 1 },
      evidence: { before_traces: TRACES_PER_SIDE, after_traces: TRACES_PER_SIDE, agents: 1, truncated: false },
      evaluated_at: expect.any(String),
    };
    expect((await history()).find(event => event.event_id === move.event_id)!.consequence).toEqual(expected);
    expect(await consequences()).toEqual([{
      event_id: move.event_id, outcome: 'regressed', verdict: 'worse_so_far', window_complete: false,
      trigger: { metric: 'failed_requests', agents: 1 },
      evidence: { before_traces: TRACES_PER_SIDE, after_traces: TRACES_PER_SIDE, agents: 1, truncated: false },
      attempts: 0, due_at_move: false, closed: true, evaluated: true,
    }]);

    const rollbackPath = `${SKILLS}${id}/labels/production/rollback/`;
    const movedRevision = (await read<{ release_revision: number }>(`${SKILLS}${id}/`)).release_revision;
    const preview = await read<Preview>(rollbackPath, { event_id: move.event_id });
    expect(preview).toEqual({
      event_id: move.event_id, label: 'production', is_protected: false, path: 'label_move',
      from: { version: 2, version_id: v2.id, digest: v2.digest }, to: { version: 1, version_id: v1.id, digest: v1.digest },
      expected_version: 2, release_revision: movedRevision, consequence: expected,
      can_rollback: true, reason: null, release: null,
    });
    // LabelRollbackRequest built from the preview, as the rollback dialog sends it.
    const body = {
      event_id: move.event_id, expected_version: preview.expected_version,
      expected_release_revision: preview.release_revision, expected_digest: preview.to.digest, note: rollbackNote,
    };

    const viewerPreview = (await viewer.api.get<Envelope<Preview>>(rollbackPath, { event_id: move.event_id })).result;
    expect(viewerPreview).toEqual({ ...preview, can_rollback: false, reason: 'permission_denied' });
    const beforeDenied = await events();
    expect(beforeDenied.map(row => [row.from_version, row.to_version])).toEqual([[null, 1], [1, 2]]);
    const denied = await viewer.api.request<Refusal>('post', rollbackPath,
      { data: body, headers: { 'Idempotency-Key': randomUUID() } });
    expect([denied.status, denied.body.code]).toEqual([403, 'permission_denied']);
    expect(await events()).toEqual(beforeDenied);
    expect((await read<Label[]>(`${SKILLS}${id}/labels/`)).map(label => [label.name, label.version]))
      .toEqual([['production', 2]]);

    const key = randomUUID();
    const sent = await owner.api.request<Envelope<Rolled>>('post', rollbackPath,
      { data: body, headers: { 'Idempotency-Key': key } });
    expect(sent.status, JSON.stringify(sent.body)).toBe(200);
    const rolled = sent.body.result;
    expect([rolled.path, rolled.label.name, rolled.label.version, rolled.label.version_id, rolled.label.is_protected,
      rolled.label.release_revision]).toEqual(['label_move', 'production', 1, v1.id, false, movedRevision + 1]);
    Object.assign(observed, { rollbackKey: key, rollbackEventId: rolled.event_id });

    expect((await read<Label[]>(`${SKILLS}${id}/labels/`)).map(label => [label.name, label.version]))
      .toEqual([['production', 1]]);
    // resolve with neither selector serves production.
    const served = await read<{ version: number; version_id: string; digest: string }>(`${SKILLS}resolve/`, { name });
    expect([served.version, served.version_id, served.digest]).toEqual([1, v1.id, v1.digest]);
    const after = await history();
    expect(after.map(event => [event.from_version, event.to_version])).toEqual([[2, 1], [1, 2], [null, 1]]);
    expect([after[0].event_id, after[0].note, after[1].event_id]).toEqual([rolled.event_id, rollbackNote, move.event_id]);
    expect(after[1].consequence).toEqual(expected);
    const receipt = await read<Record<string, string>>(`${rollbackPath}receipts/${key}/`);
    expect(receipt).toEqual({
      path: 'label_move', operation_key: key, rolled_back_event_id: move.event_id, event_id: rolled.event_id,
    });
    const rows = await events();
    expect(rows).toEqual([
      ...beforeDenied,
      { id: rolled.event_id, from_version: 2, to_version: 1, actor_id: owner.userId, note: rollbackNote },
    ]);
    expect(await probe.pg(
      "SELECT v.number, v.id::text FROM model_hub_hubskilllabel l JOIN model_hub_hubskillversion v ON v.id = l.version_id WHERE l.skill_id = $1 AND l.name = 'production'",
      [id])).toEqual([{ number: 1, id: v1.id }]);
    const receipts = await operations();
    expect(receipts).toEqual([{
      principal_key: `user:${owner.userId}`, key, result_id: rolled.event_id,
      response: { path: 'label_move', skill_id: id, label: 'production', rolled_back_event_id: move.event_id, event_id: rolled.event_id },
    }]);
    // The rollback is itself a watched production move; only the v1→v2 move has evidence to settle.
    expect((await consequences()).map(row => [row.event_id, row.outcome]))
      .toEqual([[move.event_id, 'regressed'], [rolled.event_id, null]]);

    const repeat = await owner.api.request<Refusal>('post', rollbackPath,
      { data: body, headers: { 'Idempotency-Key': randomUUID() } });
    expect([repeat.status, repeat.body.code]).toEqual([409, 'rollback_stale']);
    expect(repeat.body.detail).toEqual({ current_version: 1, release_revision: rolled.label.release_revision });
    expect(await events()).toEqual(rows);
    expect(await operations()).toEqual(receipts);
    expect((await read<Label[]>(`${SKILLS}${id}/labels/`)).map(label => [label.name, label.version]))
      .toEqual([['production', 1]]);
    observed.repeat = { status: repeat.status, body: repeat.body };
    completed = true;
  } finally {
    // A thrown expect has not set testInfo.status yet; keep the rows that explain the failure.
    if (!completed && id) {
      observed.consequenceRows = await consequences().catch(error => String(error));
      observed.labelEvents = await events().catch(error => String(error));
      if (moveEventId) observed.moveState = await moveState().catch(error => String(error));
    }
    await testInfo.attach('label-consequence-rollback', { body: JSON.stringify(observed), contentType: 'application/json' });
  }
});
