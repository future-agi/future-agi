import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { mcpSession } from '../../lib/mcp-client';
import { OBSERVATION_TYPE, stepObservationLine } from '../../lib/skill-cohort-request';
import { sha256, skillDigest } from '../../lib/skills-consumption';
import type { SkillFile, SkillFileMeta } from '../../lib/skills-consumption';

// model_hub/urls_skills_hub.py: SkillLimitsView, the configured SKILLS_MAX_* bounds (serializers/skills_hub.py:Limits).
const LIMITS = '/model-hub/skills/limits/';
// mcp_server/usage_helpers.py: FILTERED_NAMES_KEY, the count that stands in for argument names publish_skill does
// not define, and the text record_usage stores in place of an argument-check error, which can quote a file.
const FILTERED_NAMES = '[Filtered names]';
const STORED_ARGUMENT_ERROR = 'Tool call failed; invalid arguments omitted from audit log.';
// mcp_server/usage_helpers.py: ARGUMENT_ERROR_PREFIX, raised by api_executor.py before any view runs.
const ARGUMENT_ERROR = 'Invalid tool arguments: ';
// model_hub/services/skills_hub/checks.py: 40 or more characters and a "use when" trigger, so no check warns.
const DESCRIPTION = 'Use when a synthetic audit exercise needs reusable instructions for reviewing a request.';
// Plain ASCII for the near-limit references: no link, code path or credential shape that checks.py flags.
const FILLER = 'Synthetic reference text for a near-limit preview; read the request before answering.\n';
// Previews an agent client sends at once.
const PARALLEL = 4;

type Envelope<T> = { status: boolean; result: T };
// model_hub/serializers/skills_hub.py: Limits.
type Limits = { max_files: number; max_file_bytes: number; max_version_bytes: number };
// model_hub/serializers/skills_hub.py: PushPreview, the dry_run result of publish/ (services/skills_hub/versions.py).
type Preview = {
  dry_run: boolean; action: string; name: string; next_version: number | null; candidate_digest: string;
  file_count: number; total_bytes: number; checks: { summary: { errors: number; warnings: number } };
};
// model_hub/serializers/skills_hub.py: PushResult with SkillSummary and VersionSummary.
type Published = {
  skill: { id: string; name: string }; version: { id: string; number: number; digest: string; note: string };
  unchanged: boolean;
};
// mcp_server/models/session.py: MCPSession.
type SessionRow = {
  id: string; organization_id: string; workspace_id: string; transport: string;
  tool_call_count: number; error_count: number;
};
// mcp_server/models/usage.py: MCPUsageRecord.
type UsageRow = {
  session_id: string; organization_id: string; workspace_id: string; tool_name: string; tool_group: string;
  request_params: Record<string, unknown>; response_status: string; error_message: string; latency_ms: number;
};

const skillMd = (name: string, marker: string) =>
  `---\nname: ${name}\ndescription: ${DESCRIPTION}\n---\n\n# Synthetic audit skill\n\n${marker}\nRead the request before answering.\n`;
const bytesOf = (files: SkillFile[]) => files.reduce((total, file) => total + Buffer.byteLength(file.content), 0);
// mcp_server/usage_helpers.py:_file_summary: a file's path, UTF-8 size and sha256, never its text.
const summaries = (files: SkillFile[]): SkillFileMeta[] => files.map(file => ({
  path: file.path, size_bytes: Buffer.byteLength(file.content), sha256: sha256(file.content),
}));
const byPath = <T extends { path: string }>(files: T[]) => [...files].sort((a, b) => (a.path < b.path ? -1 : 1));
// Rows and previews of the parallel batch arrive in any order; each SKILL.md (files[0]) names a different skill.
const byRoot = (params: Record<string, unknown>[]) =>
  [...params].sort((a, b) => ((a.files as SkillFileMeta[])[0].sha256 < (b.files as SkillFileMeta[])[0].sha256 ? -1 : 1));

// Exactly max_files files that together stay just under max_version_bytes, none over max_file_bytes.
// ASCII only, so each file's character count is its UTF-8 size.
function nearLimitFiles(name: string, marker: string, limits: Limits): SkillFile[] {
  const root = { path: 'SKILL.md', content: skillMd(name, marker) };
  const count = limits.max_files - 1;
  const size = Math.min(limits.max_file_bytes,
    Math.floor((limits.max_version_bytes - Buffer.byteLength(root.content)) / count));
  return [root, ...Array.from({ length: count }, (_, index) => {
    const head = `# Reference ${index + 1}\n\n${marker}\n\n`;
    return { path: `references/part-${String(index + 1).padStart(3, '0')}.md`,
      content: (head + FILLER.repeat(Math.ceil(size / FILLER.length))).slice(0, size) };
  })];
}

test('SKILLS-E2E-133: an MCP agent previews, publishes and is refused, and the MCP usage log keeps only file digests', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-133', area: 'skills',
    userGoal: 'A developer\'s MCP agent previews and publishes a skill, sends one malformed publish and several near-limit previews at once, and the workspace\'s MCP usage log records every call without any skill text',
    steps: [
      'open an MCP session with the org key pair of an empty workspace',
      'preview a two-file skill with publish_skill dry_run, then publish the same files',
      'send publish_skill with files and two argument names the tool does not define',
      'send four dry-run previews at once, each with the configured maximum file count just under the version byte bound',
    ],
    backendChecks: [
      'the dry run answers create with the expected candidate digest and writes no PG model_hub_hubskill row',
      'the publish writes one skill at version 1 whose stored files equal the sent files and whose digest equals the preview candidate',
      'the malformed call answers HTTP_400 with an argument error that quotes no file text, and writes no skill',
      'PG mcp_server_mcpsession holds one streamable_http session for the workspace, counting 7 calls and 1 error',
      'PG mcp_server_mcpusagerecord holds one publish_skill row per call in that session: preview, publish and refusal in order, then the four previews',
      'each row stores per file only path, size_bytes and sha256, plus the arguments the tool defines; the refusal stores status error, the fixed omitted-arguments text and a filtered-name count of 2',
      'the synthetic marker carried in every file appears in no row\'s request_params or error_message',
      'each near-limit row\'s latency_ms is at most the batch\'s client-side elapsed time, which is recorded as an observation',
    ],
  }),
}, async ({ scopeActors, scopeProbe: probe }, testInfo) => {
  // Scope provisioning, the limits read and PG reads 60s + three sequential MCP calls and one parallel
  // batch, each bounded by the MCP client's 60s request timeout (lib/mcp-client.ts) 4 × 60s.
  test.setTimeout(300_000);
  // ScopeActors is test-scoped: ownerB's org has one empty default workspace, and its org key pair
  // (owners[1]) is the credential the MCP client sends, as SKILLS-E2E-001 reads skills over MCP.
  const actor = scopeActors.ownerB;
  const credentials = scopeActors.owners[1];
  expect(credentials.workspaceId).toBe(actor.workspaceId);
  const prefix = `e2e-skills133-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const name = `${prefix}-audit`;
  const refusedName = `${prefix}-refused`;
  const bulkNames = Array.from({ length: PARALLEL }, (_, index) => `${prefix}-bulk-${index}`);
  // Synthetic text inside every file sent: the skill stores it, the usage log must not.
  const marker = `SYNTHETIC-AUDIT-MARKER-${randomUUID()}`;
  const note = `${prefix}: first version`;
  const files: SkillFile[] = [
    { path: 'SKILL.md', content: skillMd(name, marker) },
    { path: 'references/checklist.md', content: `# Checklist\n\n${marker}\nConfirm the request is complete.\n` },
  ];
  const refusedFiles: SkillFile[] = [{ path: 'SKILL.md', content: skillMd(refusedName, marker) }];
  await testInfo.attach('skill-fixtures', { contentType: 'application/json', body: JSON.stringify({
    name, refusedName, bulkNames, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
  }) });
  const limits = (await actor.api.get<Envelope<Limits>>(LIMITS)).result;
  const session = await mcpSession(E2E.apiUrl, credentials, { clientName: 'skills-e2e' });
  // models/skills_hub.py: HubSkill, read without the ambient tenant manager.
  const skillRows = () => probe.pg<{ id: string; name: string; latest_version_number: number }>(
    'SELECT id, name, latest_version_number FROM model_hub_hubskill WHERE organization_id = $1 AND workspace_id = $2 ORDER BY name',
    [actor.organizationId, actor.workspaceId]);
  // mcp_server/usage_helpers.py:get_or_create_session reuses the connection's active streamable_http session.
  const sessionRows = () => probe.pg<SessionRow>(
    `SELECT id, organization_id, workspace_id, transport, tool_call_count, error_count
       FROM mcp_server_mcpsession WHERE organization_id = $1 AND workspace_id = $2`,
    [actor.organizationId, actor.workspaceId]);
  // record_usage writes the row before the tool result returns, so these reads need no poll.
  const usageRows = (sessionId: string) => probe.pg<UsageRow>(
    `SELECT session_id, organization_id, workspace_id, tool_name, tool_group, request_params,
            response_status, error_message, latency_ms
       FROM mcp_server_mcpusagerecord WHERE session_id = $1 ORDER BY called_at, id`, [sessionId]);
  const withMarker = (rows: UsageRow[]) => rows.filter(row =>
    (JSON.stringify(row.request_params) + row.error_message).includes(marker));

  const preview = await test.step('publish_skill dry run previews a new skill and writes nothing', async () => {
    const result = await session.callTool<Preview>('publish_skill', { files, note, dry_run: true });
    expect({ dry_run: result.dry_run, action: result.action, name: result.name, next_version: result.next_version,
      file_count: result.file_count, total_bytes: result.total_bytes })
      .toEqual({ dry_run: true, action: 'create', name, next_version: 1, file_count: 2, total_bytes: bytesOf(files) });
    expect(result.candidate_digest).toBe(skillDigest(files));
    expect(result.checks.summary).toMatchObject({ errors: 0, warnings: 0 });
    expect(await skillRows()).toEqual([]);
    return result;
  });

  const published = await test.step('publish_skill publishes the previewed files as version 1', async () => {
    const result = await session.callTool<Published>('publish_skill', { files, note });
    expect({ name: result.skill.name, number: result.version.number, note: result.version.note, unchanged: result.unchanged })
      .toEqual({ name, number: 1, note, unchanged: false });
    expect(result.version.digest).toBe(preview.candidate_digest);
    expect(await skillRows()).toEqual([{ id: result.skill.id, name, latest_version_number: 1 }]);
    // models/skills_hub.py: HubSkillVersion -> HubSkillFile -> HubSkillBlob; the skill keeps its files as sent.
    const stored = await probe.pg<{ path: string; content: string }>(
      'SELECT f.path, b.content FROM model_hub_hubskillversion v JOIN model_hub_hubskillfile f ON f.version_id = v.id JOIN model_hub_hubskillblob b ON b.id = f.blob_id WHERE v.skill_id = $1',
      [result.skill.id]);
    expect(byPath(stored)).toEqual(byPath(files));
    return result;
  });
  await testInfo.attach('published-skill', { contentType: 'application/json', body: JSON.stringify({
    skillId: published.skill.id, versionId: published.version.id, digest: published.version.digest,
  }) });

  await test.step('publish_skill refuses argument names it does not define, before any write', async () => {
    // mcp_app.py registers the tool with validate_input=False, so the executor's schema check sees them first.
    const refused = await session.callToolError('publish_skill', {
      files: refusedFiles, note, documents: refusedFiles, bundle: { 'SKILL.md': marker },
    });
    expect(refused.code).toBe('HTTP_400');
    expect(refused.message.startsWith(ARGUMENT_ERROR)).toBe(true);
    expect(refused.message).not.toContain(marker);
    expect((await skillRows()).map(row => row.name)).toEqual([name]);
  });

  const sessionId = await test.step('storage: the three calls are three digest-only rows of one MCP session', async () => {
    const sessions = await sessionRows();
    expect(sessions).toHaveLength(1);
    const { id, ...counted } = sessions[0];
    expect(counted).toEqual({ organization_id: actor.organizationId, workspace_id: actor.workspaceId,
      transport: 'streamable_http', tool_call_count: 3, error_count: 1 });
    const rows = await usageRows(id);
    expect(rows.map(row => [row.organization_id, row.workspace_id, row.tool_name, row.tool_group,
      row.response_status, row.error_message])).toEqual([
      [actor.organizationId, actor.workspaceId, 'publish_skill', 'skills', 'success', ''],
      [actor.organizationId, actor.workspaceId, 'publish_skill', 'skills', 'success', ''],
      [actor.organizationId, actor.workspaceId, 'publish_skill', 'skills', 'error', STORED_ARGUMENT_ERROR],
    ]);
    expect(rows.map(row => row.request_params)).toEqual([
      { files: summaries(files), note, dry_run: true },
      { files: summaries(files), note },
      { files: summaries(refusedFiles), note, [FILTERED_NAMES]: 2 },
    ]);
    expect(withMarker(rows)).toEqual([]);
    return id;
  });

  await test.step('four near-limit previews at once are four digest-only rows of the same session', async () => {
    expect(limits.max_files).toBeGreaterThan(1);
    const bulk = bulkNames.map(bulkName => nearLimitFiles(bulkName, marker, limits));
    for (const bulkFiles of bulk) {
      expect(bulkFiles).toHaveLength(limits.max_files);
      expect(bulkFiles.every(file => file.content.includes(marker))).toBe(true);
      expect(Math.max(...bulkFiles.map(file => Buffer.byteLength(file.content)))).toBeLessThanOrEqual(limits.max_file_bytes);
      expect(bytesOf(bulkFiles)).toBeLessThanOrEqual(limits.max_version_bytes);
    }
    const started = Date.now();
    const previews = await Promise.all(bulk.map(bulkFiles =>
      session.callTool<Preview>('publish_skill', { files: bulkFiles, dry_run: true })));
    const elapsedMs = Date.now() - started;
    // README sets no budget for MCP publish previews, so the elapsed time is recorded, not bounded.
    testInfo.annotations.push({ type: OBSERVATION_TYPE, description: stepObservationLine('e133.parallel-previews', elapsedMs) });
    await testInfo.attach('parallel-previews', { contentType: 'application/json', body: JSON.stringify({
      sessionId, limits, bytes: bulk.map(bytesOf), elapsedMs,
    }) });
    expect(previews.map(result => [result.name, result.action, result.file_count, result.total_bytes, result.candidate_digest]))
      .toEqual(bulk.map((bulkFiles, index) =>
        [bulkNames[index], 'create', bulkFiles.length, bytesOf(bulkFiles), skillDigest(bulkFiles)]));

    const sessions = await sessionRows();
    expect(sessions.map(row => [row.id, row.tool_call_count, row.error_count])).toEqual([[sessionId, 3 + PARALLEL, 1]]);
    const rows = await usageRows(sessionId);
    expect(rows).toHaveLength(3 + PARALLEL);
    const batch = rows.slice(3);
    expect(batch.map(row => [row.tool_name, row.tool_group, row.response_status, row.error_message]))
      .toEqual(Array.from({ length: PARALLEL }, () => ['publish_skill', 'skills', 'success', '']));
    expect(byRoot(batch.map(row => row.request_params)))
      .toEqual(byRoot(bulk.map(bulkFiles => ({ files: summaries(bulkFiles), dry_run: true }))));
    expect(withMarker(rows)).toEqual([]);
    // latency_ms times the executor inside each request, so it cannot exceed the batch's wall time.
    expect(Math.max(...batch.map(row => row.latency_ms))).toBeLessThanOrEqual(elapsedMs);
    expect((await skillRows()).map(row => row.name)).toEqual([name]);
  });
});
