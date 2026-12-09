import { createHash, randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { crc32, deflateSync } from 'node:zlib';
import { request, type APIRequestContext, type Locator, type Request, type Response } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { newBackendRequest } from '../../lib/backend-request';
import type { TestActor } from '../../lib/provisioning';
import { sendOtlpExport, type OtlpKeyValue, type OtlpSpan } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { assertReadyAttachmentOccurrences, assertImmutableAttachmentFacts, readAttachmentOccurrences,
  readAttachmentRefs, readAttachmentRoots, readAttachmentMessages, readAttachmentSessions,
  type AttachmentSeedFacts, type AttachmentRow } from '../../lib/attachment-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// The attachments stack (FI_ATTACHMENTS_*, the S3 double, the https origin and
// the sandboxed worker) is in docker-compose.e2e.yml only.
test.skip(process.env.E2E_STACK === 'standalone', 'Attachment storage and the https media origin are Distributed-only');
// E2E.attachmentsAppUrl is served with Caddy's internal CA (e2e/stack/attachments/Caddyfile).
test.use({ ignoreHTTPSErrors: true, viewport: {width: 1440, height: 900}, video: { mode: 'on', size: { width: 1440, height: 900 } } });

// tracer/urls.py (F01 routes); bodies are tracer/services/attachments/f01/contract.schema.json
// BootstrapRequest, UploadRequest and CompleteRequest.
const F01 = {
  session: '/tracer/v1/attachment-sessions',
  uploads: (project: string) => `/tracer/v1/projects/${project}/attachments/uploads`,
  content: (project: string, upload: string) => `/tracer/v1/projects/${project}/attachments/uploads/${upload}/content`,
  complete: (project: string, upload: string) => `/tracer/v1/projects/${project}/attachments/uploads/${upload}/complete`,
  resolve: (project: string) => `/tracer/v1/projects/${project}/attachments/resolve`,
  mediaSession: '/tracer/v1/attachment-media-sessions',
};
// tracer/serializers/project.py ProjectSerializer (also OBS-E2E-012).
const PROJECT = '/tracer/project/';
// e2e/stack/backend/e2e_attachment_scope.py: the operator opt-in; no product path exists.
const SCOPE_OPT_IN = '/tracer/e2e/attachment-scope/';
// TraceDetailDrawerV2 and CallLogsGrid read these (frontend/src/api/contracts).
const TRACE_DETAIL = (trace: string) => `/tracer/trace/${trace}/`;
const VOICE_DETAIL = '/tracer/trace/voice_call_detail/';
// TraceSessionView.destroy supports collector-only sessions (unlike the PG-only
// trace DELETE). The target below is read from CH, never inferred from a trace id.
const SESSION = (session: string) => `/tracer/trace-session/${session}/`;
// One-sided diagnostic: the deletion assertion remains unchanged when skipped.
const SKIP_DELETE = process.env.E2E_ATTACHMENTS_SKIP_DELETE === '1';
// New one-sided diagnostics (original perturb.py anchors and SKIP_DELETE stay intact).
// Change only an expected fact or only an input below, never both. None is runtime proof until run.
const DIAGNOSTIC = process.env.E2E_ATTACHMENTS_066_MUTATION ?? '';
const DIAGNOSTICS = ['', 'pg-digest', 'pg-length', 'pg-parent', 'image-uri', 'pdf-uri',
  'body-digest', 'authorized-occurrence-negative'];
// A fresh scope starts at deletion generation 0 (tracer/models/attachment.py AttachmentScope).
const DELETION_GENERATION = 0;
// tracer/urls.py "v1/attachment-media/<media_session_id>/<occurrence_id>/<grant_id>"
// (F01 traceAI #675: the gateway every player must use; legacy recording URLs and
// the old two-identity route never go through it).
const GATEWAY_PREFIX = '/tracer/v1/attachment-media/';
// F01 MediaGatewayPath: two canonical non-nil UUIDs and an opaque grant token,
// bounded to 230 characters. Validate the whole route before reading its parts.
const gatewayIds = (path: string) => {
  expect(path.length).toBeLessThanOrEqual(230);
  expect(path.startsWith(GATEWAY_PREFIX)).toBe(true);
  const ids = path.slice(GATEWAY_PREFIX.length).split('/');
  expect(ids).toHaveLength(3);
  for (const id of ids.slice(0, 2)) {
    expect(id).toMatch(/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/);
    expect(id).not.toBe('00000000-0000-0000-0000-000000000000');
  }
  expect(ids[2]).toMatch(/^[a-zA-Z0-9_-]{1,128}$/);
  return ids;
};
// playback.py SESSION_HEADER: the non-secret handle the browser's own exchange
// returned. API replays of resolve must name it with the same bearer and org.
const MEDIA_SESSION_HEADER = 'x-attachment-media-session';
// LiveKit roots as fi-collector clickhouse25exporter/converter.go liveKitJobRoot (and
// tracer/utils/otel.py resolve_observation_type) map them: an untyped, parentless
// job_entrypoint carrying lk.job_id is the conversation root; traceai_livekit binds
// the session recording on its agent_session child (view_enrichment.enrich_voice_detail).
const LIVEKIT_ROOT = 'job_entrypoint', LIVEKIT_SESSION = 'agent_session', LIVEKIT_JOB_ID = 'lk.job_id';
// Pipecat: TurnTraceObserver's root span is named "conversation"; traceai_pipecat
// attachments.mark_conversation_root sets both kinds to CONVERSATION and the
// recording binds to that root (python/voice-tests/test_pipecat_attachments.py).
const PIPECAT_ROOT = 'conversation', PIPECAT_KIND = 'CONVERSATION';
// The collector's lowercased observation_type for both roots (VoiceCallListQueryBuilder).
const CONVERSATION = 'conversation';
// Validated by the sandbox probe in tracer/tests/test_attachment_media_types.py
// (48 kHz mono Opus, 0.2 s); the only committed Ogg/Opus the probe is known to accept.
const RECORDING_OGG = readFileSync(new URL('../../../futureagi/tracer/tests/fixtures/attachments/tone.ogg', import.meta.url));
// The LiveKit call's recording: synthetic tones, not speech. 48 kHz mono Ogg/Opus from
// ffmpeg/libopus (as tone.ogg), 7 s: amplitude-modulated bursts at 0.5–1.7, 2.5–4.2 and
// 4.5–6.2 s with digital silence between; decodes to 336,000 frames (media_worker
// duration_ms = 7000). Pipecat keeps the 0.2 s tone as the no-peaks control.
const LIVEKIT_OGG = readFileSync(new URL('../../fixtures/attachments/livekit-call.ogg', import.meta.url));
const DURATION_MS = { livekit: 7000, pipecat: 200 } as const;
// The seeded LiveKit call, in ms after it starts. The transcript text is seeded with the
// trace; it is not recognised from the tones. Each turn states its call offset (which the
// Voice transcript seeks by) and its wall clock (which tool spans share).
const TURNS = [
  { role: 'user', content: 'Is my order on its way?', start: 500, end: 1700 },
  { role: 'assistant', speaker_name: 'Fulfillment', content: "I'm checking your order.", start: 2500, end: 4200 },
  { role: 'assistant', speaker_name: 'Fulfillment', content: 'It shipped today.', start: 4500, end: 6200 },
] as const;
// traceAI's LiveKit exporter keeps LiveKit's span name and carries the tool's
// name in attributes (traceai_livekit exporters/base_exporter.py).
const LOOKUP = { name: 'lookup_order', span: 'function_tool', start: 3000, end: 4000 } as const;
const INVENTORY = { name: 'check_inventory', start: 1000, end: 1400 } as const;
// RecordingSeekBar WAVEFORM_BARS and SLOT.
const WAVEFORM_BARS = 96, BAR_SLOT = 3;
// Ended, and played at least `min` ms in total: the sum of the played ranges,
// not where the last one ends.
const endedAfter = (node: HTMLAudioElement, min: number) => {
  let ms = 0;
  for (let i = 0; i < node.played.length; i++) ms += (node.played.end(i) - node.played.start(i)) * 1000;
  return [node.ended, Math.round(ms) >= min];
};
const UI_READY = 60_000;

type Media = { name: string; bytes: Buffer; mime: string; modality: string; direction: 'input' | 'output' | 'mixed';
  purpose: string; placement?: { message_index: number; part_index: number; role: string } };
type Seeded = Media & { attachmentId: string; occurrenceId: string; uploadId: string; parentSpanId: string;
  facts: Readonly<AttachmentSeedFacts> };
type SpanAttachment = { reference: { occurrence_id: string; attachment_id: string; mime_type: string; modality: string;
  direction: string; purpose?: string; message_index?: number; part_index?: number; role?: string }; status: string };
// CH trace_detail.py:_parse_content returns parsed input, not a carrier-helper projection.
type DetailEntry = { observation_span: { id: string; name: string; input: unknown; output?: unknown; attachments?: SpanAttachment[] }; children: DetailEntry[] };

const sha256 = (bytes: Buffer) => createHash('sha256').update(bytes).digest('hex');
const hex = (bytes: number) => randomUUID().replaceAll('-', '').slice(0, bytes * 2);

/** 16 kHz mono PCM, 0.5 s; the tone frequency is minted so the bytes are this run's. */
function wav(frequency: number): Buffer {
  const rate = 16_000, frames = rate / 2, data = Buffer.alloc(frames * 2);
  for (let i = 0; i < frames; i += 1) data.writeInt16LE(Math.round(8000 * Math.sin(2 * Math.PI * frequency * i / rate)), i * 2);
  const header = Buffer.alloc(44);
  header.write('RIFF', 0); header.writeUInt32LE(36 + data.length, 4); header.write('WAVE', 8);
  header.write('fmt ', 12); header.writeUInt32LE(16, 16); header.writeUInt16LE(1, 20); header.writeUInt16LE(1, 22);
  header.writeUInt32LE(rate, 24); header.writeUInt32LE(rate * 2, 28); header.writeUInt16LE(2, 32); header.writeUInt16LE(16, 34);
  header.write('data', 36); header.writeUInt32LE(data.length, 40);
  return Buffer.concat([header, data]);
}

/** An 8x6 RGB PNG of one minted colour. */
function png(rgb: [number, number, number]): Buffer {
  const chunk = (type: string, body: Buffer) => {
    const len = Buffer.alloc(4); len.writeUInt32BE(body.length);
    const typed = Buffer.concat([Buffer.from(type, 'ascii'), body]);
    const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(typed) >>> 0);
    return Buffer.concat([len, typed, crc]);
  };
  const ihdr = Buffer.alloc(13); ihdr.writeUInt32BE(8, 0); ihdr.writeUInt32BE(6, 4); ihdr.set([8, 2, 0, 0, 0], 8);
  const row = Buffer.concat([Buffer.from([0]), ...Array.from({ length: 8 }, () => Buffer.from(rgb))]);
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), chunk('IHDR', ihdr),
    chunk('IDAT', deflateSync(Buffer.concat(Array.from({ length: 6 }, () => row)))), chunk('IEND', Buffer.alloc(0))]);
}

/** A one-page PDF carrying a minted comment, with a correct xref table. */
function pdf(marker: string): Buffer {
  const objects = ['<</Type/Catalog/Pages 2 0 R>>', '<</Type/Pages/Kids[3 0 R]/Count 1>>',
    '<</Type/Page/Parent 2 0 R/MediaBox[0 0 72 72]>>'];
  let body = `%PDF-1.4\n% ${marker}\n`;
  const offsets = objects.map((object, i) => {
    const offset = Buffer.byteLength(body);
    body += `${i + 1} 0 obj\n${object}\nendobj\n`;
    return offset;
  });
  const xref = Buffer.byteLength(body);
  body += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  body += offsets.map(o => `${String(o).padStart(10, '0')} 00000 n \n`).join('');
  body += `trailer\n<</Size ${objects.length + 1}/Root 1 0 R>>\nstartxref\n${xref}\n%%EOF\n`;
  return Buffer.from(body, 'latin1');
}

/** An SDK-style observe project (default source, never 'simulator'). */
async function createProject(actor: TestActor, name: string) {
  const body = await actor.api.post<{ result: { project_id: string; name: string } }>(PROJECT, {
    name, model_type: 'GenerativeLLM', trace_type: 'observe',
  });
  expect(body.result.name).toBe(name);
  const optIn = await actor.api.post<{ project_id: string; deletion_generation: number }>(SCOPE_OPT_IN,
    { project_id: body.result.project_id });
  expect(optIn).toMatchObject({ project_id: body.result.project_id, deletion_generation: DELETION_GENERATION });
  return body.result.project_id;
}

/** F01 bootstrap -> initialize -> PUT -> complete, each with the actor's org API key. */
async function upload(api: APIRequestContext, actor: TestActor, projectName: string, projectId: string,
  traceHex: string, media: (Media & { parentSpanId: string })[]) {
  const keys = { 'X-Api-Key': actor.apiKey, 'X-Secret-Key': actor.secretKey };
  const session = { capture_session_id: randomUUID(), correlation_nonce: randomUUID() };
  const boot = await api.post(F01.session, {
    headers: { ...keys, 'Idempotency-Key': randomUUID() },
    data: { schema_versions: [1], project_name: projectName, project_type: 'observe', ...session },
  });
  expect(boot.status(), await boot.text()).toBe(200);
  const booted = await boot.json() as { scope: { project_id: string }; policy: { version: string; enabled: boolean } };
  expect(booted.scope.project_id).toBe(projectId);
  expect(booted.policy.enabled).toBe(true);
  const seeded: Seeded[] = [];
  for (const item of media) {
    const ids = { attachment_id: randomUUID(), occurrence_id: randomUUID() };
    // Freeze the independent oracle BEFORE any upload request. Never derive expected
    // bytes/hash/parent/placement from a serializer, read-back, carrier or mutable request.
    const facts: Readonly<AttachmentSeedFacts> = Object.freeze({
      occurrence: ids.occurrence_id, attachment: ids.attachment_id,
      organization_id: actor.organizationId, workspace_id: actor.workspaceId, project_id: projectId,
      capture_session: session.capture_session_id, correlation_nonce: session.correlation_nonce, writer_kind: 'api_key',
      trace_id: dashed(traceHex), span_id: item.parentSpanId, direction: item.direction, purpose: item.purpose,
      message_index: item.placement?.message_index ?? null, part_index: item.placement?.part_index ?? null,
      // F01 UploadRequest has indices but no role/channel; contract.py:PLACEMENT_FIELDS
      // keeps those reference-only fields NULL on upload-backed occurrences. The OTLP
      // carrier still has its original user role; do not turn that into a PG oracle.
      role: null, mime_type: item.mime, verified_mime_type: item.mime,
      verified_byte_length: String(item.bytes.length), verified_sha256: sha256(item.bytes),
    });
    const init = await api.post(F01.uploads(projectId), {
      headers: { ...keys, 'Idempotency-Key': randomUUID() },
      data: {
        schema_version: 1, ...ids,
        association: { ...session, parent: { trace_id: traceHex, span_id: item.parentSpanId } },
        policy_version: booted.policy.version, deletion_generation: DELETION_GENERATION,
        mime_type: item.mime, modality: item.modality, direction: item.direction, source_kind: 'Bytes',
        purpose: item.purpose, declared_bytes: item.bytes.length,
        ...(item.placement ? { message_index: item.placement.message_index, part_index: item.placement.part_index } : {}),
      },
    });
    expect(init.status(), await init.text()).toBe(201);
    const created = await init.json() as { upload_id: string; write_capability: string; state: string };
    expect(created.state).toBe('pending_upload');
    const bearer = { Authorization: `Bearer ${created.write_capability}` };
    const put = await api.put(F01.content(projectId, created.upload_id), {
      headers: { ...bearer, 'Content-Type': 'application/octet-stream' }, data: item.bytes,
    });
    expect(put.status(), await put.text()).toBe(200);
    const done = await api.post(F01.complete(projectId, created.upload_id), {
      headers: { ...bearer, 'Idempotency-Key': randomUUID() },
      data: { policy_version: booted.policy.version, deletion_generation: DELETION_GENERATION },
    });
    expect(done.status(), await done.text()).toBe(202);
    seeded.push({ ...item, facts, attachmentId: ids.attachment_id, occurrenceId: ids.occurrence_id, uploadId: created.upload_id });
  }
  return { session, seeded };
}

const str = (key: string, value: string): OtlpKeyValue => ({ key, value: { stringValue: value } });
/** F01 SpanAttributes: schema_version is an OTLP int (fi-collector normalization/attachments.go). */
function carriers(session: { capture_session_id: string; correlation_nonce: string }, items: Seeded[]): OtlpKeyValue[] {
  return [
    { key: 'fi.attachment.schema_version', value: { intValue: '1' } },
    str('fi.attachment.refs', JSON.stringify(items.map(item => ({
      attachment_id: item.attachmentId, occurrence_id: item.occurrenceId, direction: item.direction,
      modality: item.modality, mime_type: item.mime, purpose: item.purpose, ...(item.placement ?? {}),
    })))),
    str('fi.attachment.capture_session_id', session.capture_session_id),
    str('fi.attachment.correlation_nonce', session.correlation_nonce),
  ];
}

function flatten(entries: DetailEntry[]): DetailEntry['observation_span'][] {
  return entries.flatMap(entry => [entry.observation_span, ...flatten(entry.children ?? [])]);
}

const isResolve = (projectId: string) => (response: Response) =>
  new URL(response.url()).pathname === F01.resolve(projectId) && response.request().method() === 'POST';
/** The browser's own resolve credentials: bearer, org, workspace and its media-session handle. */
const browserResolveHeaders = async (response: Response, origin: string) => {
  const sent = await response.request().allHeaders();
  expect(response.status()).toBe(200);
  expect(sent.authorization).toMatch(/^Bearer \S+$/);
  expect(sent.origin).toBe(origin);
  expect(sent[MEDIA_SESSION_HEADER]).toMatch(/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/);
  expect(sent[MEDIA_SESSION_HEADER]).not.toBe('00000000-0000-0000-0000-000000000000');
  const grants = await response.json() as { items: Grant[] };
  for (const grant of grants.items.filter(item => item.status === 'ready')) {
    expect(gatewayIds(grant.gateway_path!).slice(0, 2))
      .toStrictEqual([sent[MEDIA_SESSION_HEADER], grant.occurrence_id]);
  }
  const headers: Record<string, string> = { Origin: origin, 'Content-Type': 'application/json' };
  for (const key of ['authorization', 'x-organization-id', 'x-workspace-id', MEDIA_SESSION_HEADER])
    if (sent[key]) headers[key] = sent[key];
  return headers;
};
const dashed = (hex32: string) =>
  `${hex32.slice(0, 8)}-${hex32.slice(8, 12)}-${hex32.slice(12, 16)}-${hex32.slice(16, 20)}-${hex32.slice(20)}`;
type Grant = { occurrence_id: string; status: string; gateway_path?: string; expires_at?: string };
type VoiceDetail = { result: { recording_attachment?: { occurrence_id: string; state: string;
  parent: { trace_id: string; span_id: string }; manifest?: { duration_ms: number; layout: string; codec: string; container: string } } } };

test('OBS-E2E-066: a recorded voice call and a traced image play and render on the trace for a signed-in user', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-066', area: 'observe',
    userGoal: 'A developer opens SDK-shaped LiveKit and Pipecat recordings in trace and Voice players, follows a call\'s tool use beside its speech, sees an image where the model saw it, and deletes the LiveKit session to revoke its media without affecting Pipecat',
    steps: [
      'create a voice project and an observe project (SDK source, not simulator) and opt both into attachments (operator step, test-image endpoint)',
      'with the org API key, bootstrap an F01 capture session per trace and upload a LiveKit and a Pipecat Ogg/Opus call recording, a WAV, a placed PNG and a PDF (initialize, PUT, complete)',
      'send through the collector a 7 s LiveKit call (untyped job_entrypoint root with lk.job_id and three timed turns, agent_session child carrying the recording, a nested lookup_order tool span), a Pipecat call (CONVERSATION root carrying the recording, a check_inventory tool span, no transcript) and the model trace',
      'on the https app origin, open the LiveKit trace, select agent_session and open Conversation: see lookup_order between the turns around it, seek by clicking turns while paused, select lookup_order to open its span on the right without moving the recording, and play to the native end',
      'open the Pipecat trace and play the root\'s recording to the end with peaks unavailable, with check_inventory listed under it as background activity',
      'revisit the LiveKit recording after its derivative is ready: see tall waveform bars for the tones and none for silence, move the paused media by clicking turns, and watch the waveform while real audio plays',
      'open the model trace, select the model span, switch to Chat and see the PNG inside user message 2',
      'play the WAV beside turn.audio in Attributes, and download the PDF, which has no inline preview',
      'open each call on the dedicated Voice full-page route and play its Attachment recording to the end',
      'delete only the LiveKit CH session through the supported session API',
    ],
    backendChecks: [
      'PG: exactly the five seeded occurrences have their own scope, capture binding, trace/span and placement, ready Attachment-owned verified MIME/length/sha256 equal to the pre-upload ledger, and complete immutable version and storage binding',
      'CH spans FINAL: each parent carries exactly the seeded refs, both voice roots remain parentless conversation roots, and stored input plus trace-detail input retain image/PDF fi-attachment occurrence URIs independently of placement and carrier construction',
      'API: voice detail projects each call\'s recording as ready on its own parent span with a mixed Ogg/Opus manifest of 7,000 ms (LiveKit) and 200 ms (Pipecat), and the trace detail projects exactly the seeded attachments as ready and carries the tool span\'s seeded input and output, which Conversation never renders',
      'API: the viewer gateway serves all five originals with fixture length/MIME/sha256, recording Range/HEAD and renewal preserve exact bytes, anonymous media is denied and resolve without credentials is 401; a known authorized attachment UUID used as an occurrence is not_found',
      'API: the waveform uses the selected peaks grant, its actual gateway bytes and their dimension header; the unavailable-peaks slider remains keyboard operable',
      'API: every media request the page made went through the gateway for exactly the three loaded audio occurrences (zero legacy requests)',
      'API and PG: deleting the CH-only LiveKit session returns 204, immediately denies the unchanged unexpired cookie/grant and tombstones its occurrence while complete immutable facts survive; Pipecat remains playable with unchanged bytes. Physical erasure is separate storage qualification',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(960_000);
  // 90s seed + 2*60s ASYNC_JOB + 15s SPAN_VISIBLE + 2*60s voice projection
  // + 6*60s UI_READY + 3*40s direct API + 60s for three 7 s playbacks + 75s headroom = 960s.
  // No suite change/retries.
  expect(DIAGNOSTICS).toContain(DIAGNOSTIC);
  const api = await newBackendRequest({ baseURL: E2E.apiUrl });
  const anonymous = await request.newContext({ baseURL: E2E.attachmentsAppUrl, ignoreHTTPSErrors: true });
  // Every media fetch the page makes; the last step asserts they all used the gateway.
  const media: string[] = [];
  page.on('request', r => { if (r.resourceType() === 'media') media.push(new URL(r.url()).pathname); });
  try {
    const { suffix, voiceProject, traceProject, livekitTraceId, pipecatTraceId, traceId,
      livekitRoot, livekitSession, pipecatRoot, llmSpan, livekitRecording, pipecatRecording,
      image, audio, document, traced, userText, expectedMessageInput,
      lookupSpan, inventorySpan, toolCanaries } = await test.step('seed: original synthetic F01 media and SDK-shaped trees', async () => {
      const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
      const voiceName = `e2e-att-voice-${suffix}`, traceName = `e2e-att-trace-${suffix}`;
      const jobId = `e2e-att-job-${suffix}`, userText = `e2e-att-user-${suffix}`;
      // fi-collector clickhouse25exporter/converter.go maps session.id to a
      // project-scoped deterministic trace_session_id. Calls must not share it.
      const livekitSessionName = `e2e-att-lk-${suffix}`, pipecatSessionName = `e2e-att-pc-${suffix}`;
      const voiceProject = await createProject(actor, voiceName);
      const traceProject = await createProject(actor, traceName);
      const livekitTrace = hex(16), pipecatTrace = hex(16), trace = hex(16);
      const livekitRoot = hex(8), livekitSession = hex(8), pipecatRoot = hex(8), traceRoot = hex(8), llmSpan = hex(8);
      const lookupSpan = hex(8), inventorySpan = hex(8);
      // Tool payloads minted for this run: present in span detail, never in Conversation.
      const toolCanaries = [`e2e-att-tool-in-${suffix}`, `e2e-att-tool-out-${suffix}`] as const;
      const tone = 300 + (Date.now() % 500);
      const colour: [number, number, number] = [Date.now() % 256, 40, 200];
      const recordingMedia = (bytes: Buffer) => ({ bytes, mime: 'audio/ogg', modality: 'audio', direction: 'mixed' as const,
        purpose: 'conversation_recording' });

      const livekit = await upload(api, actor, voiceName, voiceProject, livekitTrace, [
        { name: 'livekit-recording', ...recordingMedia(LIVEKIT_OGG), parentSpanId: livekitSession },
      ]);
      const pipecat = await upload(api, actor, voiceName, voiceProject, pipecatTrace, [
        { name: 'pipecat-recording', ...recordingMedia(RECORDING_OGG), parentSpanId: pipecatRoot },
      ]);
      const traced = await upload(api, actor, traceName, traceProject, trace, [
        { name: 'image', bytes: png(colour), mime: 'image/png', modality: 'image', direction: 'input',
          purpose: 'model_input', placement: { message_index: 1, part_index: 1, role: 'user' }, parentSpanId: llmSpan },
        { name: 'audio', bytes: wav(tone), mime: 'audio/wav', modality: 'audio', direction: 'input',
          purpose: 'turn_recording', parentSpanId: llmSpan },
        { name: 'pdf', bytes: pdf(`e2e-att-${suffix}`), mime: 'application/pdf', modality: 'document', direction: 'input',
          purpose: 'document', placement: { message_index: 1, part_index: 2, role: 'user' }, parentSpanId: llmSpan },
      ]);
      const [livekitRecording] = livekit.seeded;
      const [pipecatRecording] = pipecat.seeded;
      const [image, audio, document] = traced.seeded;

      const start = BigInt(Date.now() - 5_000) * 1_000_000n, end = start + 3_000_000_000n;
      const span = (traceId: string, spanId: string, name: string, attributes: OtlpKeyValue[], parentSpanId?: string): OtlpSpan => ({
        traceId, spanId, name, kind: 1, startTimeUnixNano: String(start), endTimeUnixNano: String(end),
        ...(parentSpanId ? { parentSpanId } : {}), attributes,
      });
      const resource = (projectName: string) => ({ attributes: [str('project_name', projectName), str('project_type', 'observe')] });
      // The LiveKit call runs 7 s and ended 3 s ago; offsets are ms after it starts.
      const callStart = Date.now() - 10_000;
      const callNs = (ms: number) => String(BigInt(callStart + ms) * 1_000_000n);
      const timed = (base: OtlpSpan, from: number, to: number): OtlpSpan =>
        ({ ...base, startTimeUnixNano: callNs(from), endTimeUnixNano: callNs(to) });
      expect(image.attachmentId).not.toBe(image.occurrenceId);
      expect(document.attachmentId).not.toBe(document.occurrenceId);
      // Literal expected content from minted identities, not messages/carriers/placement output.
      const expectedMessageInput = [
        { role: 'system', content: 'Describe what the user shows you.' },
        { role: 'user', content: [{ type: 'text', text: userText },
          { type: 'image_url', image_url: { url: `fi-attachment:${image.occurrenceId}` } },
          { type: 'file', file: { file_id: `fi-attachment:${document.occurrenceId}` } }] },
      ];
      const messages = JSON.stringify([
        { role: 'system', content: 'Describe what the user shows you.' },
        { role: 'user', content: [{ type: 'text', text: userText },
          { type: 'image_url', image_url: { url: `fi-attachment:${DIAGNOSTIC === 'image-uri' ? image.attachmentId : image.occurrenceId}` } },
          { type: 'file', file: { file_id: `fi-attachment:${DIAGNOSTIC === 'pdf-uri' ? document.attachmentId : document.occurrenceId}` } }] },
      ]);
      const cfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey };
      await sendOtlpExport(api, cfg, { resourceSpans: [{ resource: resource(voiceName), scopeSpans: [{
        scope: { name: 'livekit-agents' }, spans: [
          // No fi.span.kind: the LiveKit SDK marks no root; the collector maps it.
          // Voice detail reads the call transcript from the conversation root.
          timed(span(livekitTrace, livekitRoot, LIVEKIT_ROOT, [str(LIVEKIT_JOB_ID, jobId), str('session.id', livekitSessionName),
            str('fi.conversation.transcript', JSON.stringify(TURNS.map(({ start, end, ...turn }) => ({ ...turn,
              start_time_seconds: start / 1000, end_time_seconds: end / 1000,
              timestamp: new Date(callStart + start).toISOString() }))))]), 0, DURATION_MS.livekit),
          timed(span(livekitTrace, livekitSession, LIVEKIT_SESSION,
            [str('session.id', livekitSessionName), ...carriers(livekit.session, [livekitRecording])], livekitRoot),
            0, DURATION_MS.livekit),
          // A tool call while the agent says it is checking the order.
          timed(span(livekitTrace, lookupSpan, LOOKUP.span, [str('fi.span.kind', 'TOOL'),
            str('gen_ai.tool.name', LOOKUP.name), str('lk.function_tool.name', LOOKUP.name),
            str('lk.function_tool.id', `call-${suffix}`),
            str('session.id', livekitSessionName), str('input.value', JSON.stringify({ order: toolCanaries[0] })),
            str('output.value', JSON.stringify({ status: toolCanaries[1] }))], livekitSession), LOOKUP.start, LOOKUP.end),
        ] }, {
        scope: { name: 'pipecat' }, spans: [
          span(pipecatTrace, pipecatRoot, PIPECAT_ROOT, [str('fi.span.kind', PIPECAT_KIND), str('gen_ai.span.kind', PIPECAT_KIND),
            str('session.id', pipecatSessionName), ...carriers(pipecat.session, [pipecatRecording])]),
          // Today's real shape: a traced call with no transcript, only its spans.
          { ...span(pipecatTrace, inventorySpan, INVENTORY.name, [str('fi.span.kind', 'tool'),
            str('session.id', pipecatSessionName)], pipecatRoot),
            startTimeUnixNano: String(start + BigInt(INVENTORY.start) * 1_000_000n),
            endTimeUnixNano: String(start + BigInt(INVENTORY.end) * 1_000_000n) },
        ] }] }] });
      await sendOtlpExport(api, cfg, { resourceSpans: [{ resource: resource(traceName), scopeSpans: [{
        scope: { name: 'e2e-attachments' }, spans: [
          span(trace, traceRoot, `e2e.att-agent-${suffix}`, [str('fi.span.kind', 'agent')]),
          span(trace, llmSpan, `e2e.att-llm-${suffix}`, [str('fi.span.kind', 'llm'), str('input.value', messages),
            str('input.mime_type', 'application/json'), str('output.value', `e2e-att-answer-${suffix}`),
            str('turn.audio', `fi-attachment:${audio.occurrenceId}`), ...carriers(traced.session, [image, audio, document])], traceRoot),
        ] }] }] });
      const livekitTraceId = dashed(livekitTrace), pipecatTraceId = dashed(pipecatTrace), traceId = dashed(trace);
      const voiceSeeded = [livekitRecording, pipecatRecording];
      await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
        voiceProject, traceProject, livekitTraceId, pipecatTraceId, traceId, livekitRoot, livekitSession, pipecatRoot,
        traceRoot, llmSpan, jobId, livekitSessionName, pipecatSessionName, lookupSpan, inventorySpan,
        callStart: new Date(callStart).toISOString(), turns: TURNS, lookup: LOOKUP, inventory: INVENTORY,
        occurrences: [...voiceSeeded, ...traced.seeded].map(({ bytes, ...rest }) => ({ ...rest, sha256: sha256(bytes), size: bytes.length })),
      }) });

      return { suffix, voiceProject, traceProject, livekitTraceId, pipecatTraceId, traceId,
        livekitRoot, livekitSession, pipecatRoot, llmSpan, livekitRecording, pipecatRecording,
        image, audio, document, traced, userText, expectedMessageInput, lookupSpan, inventorySpan, toolCanaries };
    }, { timeout: 90_000 });
    const allSeeded = [livekitRecording, pipecatRecording, ...traced.seeded];
    const readAll = async () => [
      ...await readAttachmentOccurrences(probe, { organizationId: actor.organizationId,
        workspaceId: actor.workspaceId, projectId: voiceProject }, [livekitRecording.occurrenceId, pipecatRecording.occurrenceId]),
      ...await readAttachmentOccurrences(probe, { organizationId: actor.organizationId,
        workspaceId: actor.workspaceId, projectId: traceProject }, traced.seeded.map(item => item.occurrenceId)),
    ];
    // Expected-only diagnostics: the input fixture and actual stored rows stay untouched.
    const expectedFacts = allSeeded.map(item => ({ ...item.facts }));
    if (DIAGNOSTIC === 'pg-digest') expectedFacts[0].verified_sha256 = '0'.repeat(64);
    if (DIAGNOSTIC === 'pg-length') expectedFacts[0].verified_byte_length = String(livekitRecording.bytes.length + 1);
    if (DIAGNOSTIC === 'pg-parent') expectedFacts[0].span_id = livekitRoot;
    let beforeDeletion: AttachmentRow[] = [];
    await test.step('storage: PG occurrences bound and ready with complete independent verified facts', async () => {
      await expect(async () => {
        const rows = await readAll();
        assertReadyAttachmentOccurrences(rows, expectedFacts);
        beforeDeletion = rows;
      }).toPass(POLL.ASYNC_JOB);
      // Only fingerprints of server-assigned locators/versions are attached, never raw storage keys.
      await testInfo.attach('verified-facts', { contentType: 'application/json', body: JSON.stringify(beforeDeletion.map(row => ({
        occurrence: row.occurrence, attachment: row.attachment, captureSession: row.capture_session,
        trace: row.trace_id, span: row.span_id, bytes: row.verified_byte_length, sha256: row.verified_sha256,
        mime: row.verified_mime_type, bindingId: row.storage_binding_id, bindingFingerprint: row.binding_fingerprint,
        versionFingerprint: sha256(Buffer.from(row.verified_storage_version)), keyFingerprint: sha256(Buffer.from(row.verified_storage_key)),
      }))) });
    });

    await test.step('storage: CH spans FINAL carry the refs; both voice roots are conversation roots', async () => {
      const refs = async (projectId: string, traceKey: string) => (await readAttachmentRefs(probe, projectId, traceKey))
        .map(row => ({ id: row.id, occurrences: (JSON.parse(row.refs) as { occurrence_id: string }[]).map(r => r.occurrence_id).sort() }));
      const roots = (traceKey: string) => readAttachmentRoots(probe, voiceProject, traceKey);
      const storedMessages = async () => (await readAttachmentMessages(probe, traceProject, traceId, llmSpan))
        .map(row => ({ id: row.id, input: JSON.parse(row.input), input_attribute: JSON.parse(row.input_attribute) }));
      // Collector refs and roots share one SPAN_VISIBLE budget, retaining exact sets.
      await expect.poll(async () => [
        await refs(voiceProject, livekitTraceId), await refs(voiceProject, pipecatTraceId), await refs(traceProject, traceId),
        [...await roots(livekitTraceId), ...await roots(pipecatTraceId)], await storedMessages(),
      ], POLL.SPAN_VISIBLE).toStrictEqual([
        [{ id: livekitSession, occurrences: [livekitRecording.occurrenceId] }],
        [{ id: pipecatRoot, occurrences: [pipecatRecording.occurrenceId] }],
        [{ id: llmSpan, occurrences: traced.seeded.map(item => item.occurrenceId).sort() }],
        [{ id: livekitRoot, name: LIVEKIT_ROOT, observation_type: CONVERSATION },
          { id: pipecatRoot, name: PIPECAT_ROOT, observation_type: CONVERSATION }],
        [{ id: llmSpan, input: expectedMessageInput, input_attribute: expectedMessageInput }],
      ]);
    });

    await test.step('API: voice detail projects each call\'s recording on its own parent span', async () => {
      const projection = async (voiceTraceId: string) => (await actor.api.get<VoiceDetail>(VOICE_DETAIL,
        { trace_id: voiceTraceId, project_id: voiceProject })).result.recording_attachment ?? null;
      const ready = (item: Seeded, voiceTraceId: string, durationMs: number) => ({
        occurrence_id: item.occurrenceId, state: 'ready', parent: { trace_id: voiceTraceId, span_id: item.parentSpanId },
        manifest: expect.objectContaining({ duration_ms: durationMs, layout: 'mixed', codec: 'opus', container: 'ogg' }),
      });
      await expect.poll(() => projection(livekitTraceId), { timeout: UI_READY })
        .toEqual(ready(livekitRecording, livekitTraceId, DURATION_MS.livekit));
      await expect.poll(() => projection(pipecatTraceId), { timeout: UI_READY })
        .toEqual(ready(pipecatRecording, pipecatTraceId, DURATION_MS.pipecat));
    });

    const tracesTab = (projectId: string) => `${E2E.attachmentsAppUrl}/dashboard/observe/${projectId}/llm-tracing?tab=traces`;
    const openTrace = async (projectId: string, id: string) => {
      const detail = page.waitForResponse(r => new URL(r.url()).pathname === TRACE_DETAIL(id)
        && r.request().method() === 'GET', { timeout: UI_READY });
      await page.goto(tracesTab(projectId));
      await page.locator(`.clean-data-table:visible .ag-row[row-id="${id}"] [col-id="trace_name"]`).click({ timeout: UI_READY });
      const body = await (await detail).json() as { result: { observation_spans: DetailEntry[] } };
      return { spans: flatten(body.result.observation_spans),
        drawer: page.locator('.MuiDrawer-paper:visible').filter({ has: page.getByText(id, { exact: true }) }) };
    };
    const snapshot = async (name: string) => {
      const path = testInfo.outputPath(`${name}.png`);
      await page.screenshot({path});
      await testInfo.attach(name, {path, contentType:'image/png'});
    };
    const exactResolve = (project:string, item:Seeded, traceKey:string, representation:string) => (r:Response) => {
      if (!isResolve(project)(r)) return false;
      const items = r.request().postDataJSON()?.items;
      return items?.length===1 && items[0].occurrence_id===item.occurrenceId && items[0].representation===representation
        && items[0].parent?.trace_id.replaceAll('-','')===traceKey.replaceAll('-','') && items[0].parent?.span_id===item.parentSpanId;
    };
    // Spoken turns and the tool row, in Conversation's own list order.
    const conversationRows = /^(Is my order on its way\?|I'm checking your order\.|It shipped today\.|lookup_order)$/;
    const playRecording = async (drawer: Locator, item: Seeded, name: string) => {
      const live = item===livekitRecording, traceKey = live?livekitTraceId:pipecatTraceId;
      const durationMs = live ? DURATION_MS.livekit : DURATION_MS.pipecat;
      await expect(drawer.getByRole('button',{name:'Load audio: Mixed recording'})).toHaveCount(0);
      await expect(drawer.getByLabel('Span attachments')).toHaveCount(0);
      // Exercise an optional derivative outage without intercepting any playable grant or audio byte.
      const fallbackRoute = F01.resolve(voiceProject);
      if(!live) await page.route(`**${fallbackRoute}`,route=>route.request().postDataJSON()?.items?.every((i:{representation:string})=>i.representation==='peaks') ? route.abort() : route.continue());
      const resolved = page.waitForResponse(exactResolve(voiceProject,item,traceKey,'playable'), { timeout: UI_READY });
      await drawer.getByRole('button',{name:'Conversation',exact:true}).click();
      const response = await resolved;
      const grants = await response.json() as { items: Grant[] };
      expect(grants.items.map(g => [g.occurrence_id, g.status])).toStrictEqual([[item.occurrenceId, 'ready']]);
      const panel=drawer.getByRole('region',{name:'Conversation',exact:true});
      const play=panel.getByRole('button',{name:'Play recording',exact:true});
      const player=panel.locator('audio');
      await expect(player).toHaveCount(1);
      const slider=panel.getByRole('slider',{name:'Recording position'});
      if(live){
        // The tool sits between the turns around it on the clock spans and turns share.
        await expect(panel.getByText(conversationRows))
          .toHaveText([TURNS[0].content, TURNS[1].content, LOOKUP.name, TURNS[2].content]);
        const tool = panel.getByRole('button', { exact: true,
          name: `View span ${LOOKUP.name}, tool call, from 0:03.0 to 0:04.0 after call start` });
        await expect(tool).toHaveText(`Tool call${LOOKUP.name}0:03.0–0:04.0`);
        // Clicking a transcript turn seeks the recording to that turn, as in Voice Observability.
        await panel.getByText(TURNS[2].content,{exact:true}).click();
        await expect(slider).toHaveValue('4.5');
        await expect(play).toBeVisible();
        await panel.getByText(TURNS[1].content,{exact:true}).click();
        await expect(slider).toHaveValue('2.5');
        // The tool row opens its own span on the right and leaves the recording where it is.
        await expect(drawer.getByText(livekitSession, { exact: true })).toBeVisible();
        await tool.click();
        await expect(drawer.getByText(lookupSpan, { exact: true })).toBeVisible();
        await expect(drawer.getByText(livekitSession, { exact: true })).toHaveCount(0);
        await expect(panel).toBeVisible();
        await expect(slider).toHaveValue('2.5');
        // Its payload stays in span detail (asserted on the API above), never in Conversation.
        const conversation = await panel.textContent() ?? '';
        for (const canary of toolCanaries) expect(conversation).not.toContain(canary);
        await snapshot('conversation');
      } else {
        await expect(panel.getByTestId('recording-waveform')).toHaveCount(0);
        // No transcript: the call's tool still shows, timed from the call start.
        await expect(panel.getByTestId('call-activity-row')).toHaveCount(1);
        await expect(panel.getByRole('region', { name: 'Background activity', exact: true }).getByRole('button', { exact: true,
          name: `View span ${INVENTORY.name}, tool call, from 0:01.0 to 0:01.4 after call start` })).toBeVisible();
        await snapshot('seek-bar');
      }
      await slider.focus(); await slider.press('End'); await expect(slider).toHaveValue(String(durationMs / 1000));
      await slider.press('Home'); await expect(slider).toHaveValue('0');
      await play.click();
      await expect.poll(() => player.evaluate((node: HTMLAudioElement) => node.readyState >= 1), { timeout: UI_READY }).toBe(true);
      // Native end; a long call must have played close to its whole length.
      const minPlayedMs = live ? durationMs - 300 : 150;
      await expect.poll(() => player.evaluate(endedAfter, minPlayedMs), { timeout: UI_READY }).toStrictEqual([true, true]);
      await testInfo.attach(name, { body: await page.screenshot(), contentType: 'image/png' });
      if(!live) await page.unroute(`**${fallbackRoute}`);
      const headers = await browserResolveHeaders(response, E2E.attachmentsAppUrl);
      // The grant names exactly the session this resolve selected.
      expect(gatewayIds(grants.items[0].gateway_path!)[0]).toBe(headers[MEDIA_SESSION_HEADER]);
      return { grant: grants.items[0], headers };
    };

    let livekitGrant: Grant = { occurrence_id: '', status: '' };
    let viewerHeaders: Record<string, string> = {};
    await test.step('UI: the LiveKit call recording plays to its end, with its tool call between the turns', async () => {
      const { spans, drawer } = await openTrace(voiceProject, livekitTraceId);
      expect(spans.filter(s => s.attachments?.length).map(s => ({ id: s.id, name: s.name,
        attachments: s.attachments!.map(a => [a.reference.occurrence_id, a.status]) })))
        .toStrictEqual([{ id: livekitSession, name: LIVEKIT_SESSION, attachments: [[livekitRecording.occurrenceId, 'ready']] }]);
      // Positive control for the payload check in Conversation: span detail carries both.
      const lookup = spans.filter(s => s.id === lookupSpan);
      expect(lookup.map(s => s.name)).toStrictEqual([LOOKUP.span]);
      const payload = JSON.stringify([lookup[0].input, lookup[0].output]);
      for (const canary of toolCanaries) expect(payload).toContain(canary);
      await drawer.getByText(LIVEKIT_SESSION, { exact: true }).first().click({ timeout: UI_READY });
      ({ grant: livekitGrant, headers: viewerHeaders } = await playRecording(drawer, livekitRecording, 'livekit-player'));
    }, { timeout: UI_READY + 30_000 });

    const viewer = page.context().request;
    const gateway = (path: string) => `${E2E.attachmentsAppUrl}${path}`;
    const resolveAs = (headers: Record<string, string>, item: Seeded, traceKey: string) =>
      viewer.post(gateway(F01.resolve(voiceProject)), { headers, data: { items: [{ occurrence_id: item.occurrenceId,
        parent: { trace_id: traceKey, span_id: item.parentSpanId }, representation: 'original' }] } });
    await test.step('API: the gateway serves the whole recording, Range, HEAD and a renewed grant; no session is denied', async () => {
      const path = livekitGrant.gateway_path!;
      expect(gatewayIds(path).slice(0, 2))
        .toStrictEqual([viewerHeaders[MEDIA_SESSION_HEADER], livekitRecording.occurrenceId]);
      const whole = await viewer.get(gateway(path));
      expect(whole.status()).toBe(200);
      expect(whole.headers()['content-type']).toBe('audio/ogg');
      expect(sha256(Buffer.from(await whole.body()))).toBe(sha256(LIVEKIT_OGG));
      const ranged = await viewer.get(gateway(path), { headers: { Range: 'bytes=0-3' } });
      expect(ranged.status()).toBe(206);
      expect(ranged.headers()['content-range']).toBe(`bytes 0-3/${LIVEKIT_OGG.length}`);
      expect(Buffer.from(await ranged.body()).equals(LIVEKIT_OGG.subarray(0, 4))).toBe(true);
      // Renewal: a fresh resolve mints a new grant for the same occurrence, and the
      // player's next Range continues the same byte timeline from where it left off.
      const renewal = await resolveAs(viewerHeaders, livekitRecording, livekitTraceId);
      expect(renewal.status(), await renewal.text()).toBe(200);
      const [renewed] = (await renewal.json() as { items: Grant[] }).items;
      expect([renewed.occurrence_id, renewed.status]).toStrictEqual([livekitRecording.occurrenceId, 'ready']);
      expect(renewed.gateway_path).not.toBe(path);
      const renewedPath = renewed.gateway_path!;
      expect(gatewayIds(renewedPath).slice(0, 2))
        .toStrictEqual([viewerHeaders[MEDIA_SESSION_HEADER], livekitRecording.occurrenceId]);
      const middle = Math.floor(LIVEKIT_OGG.length / 2);
      const resumed = await viewer.get(gateway(renewedPath), { headers: { Range: `bytes=${middle}-` } });
      expect(resumed.status()).toBe(206);
      expect(resumed.headers()['content-range']).toBe(`bytes ${middle}-${LIVEKIT_OGG.length - 1}/${LIVEKIT_OGG.length}`);
      expect(Buffer.from(await resumed.body()).equals(LIVEKIT_OGG.subarray(middle))).toBe(true);
      const head = await viewer.head(gateway(renewedPath));
      expect([head.status(), head.headers()['content-type'], head.headers()['content-length']])
        .toStrictEqual([200, 'audio/ogg', String(LIVEKIT_OGG.length)]);
      const denied = await anonymous.get(path, { headers: { Range: 'bytes=0-3' } });
      expect(denied.status()).toBe(404);
      const unauthenticated = await anonymous.post(F01.resolve(voiceProject), {
        headers: { Origin: E2E.attachmentsAppUrl, 'Content-Type': 'application/json' },
        data: { items: [{ occurrence_id: livekitRecording.occurrenceId,
          parent: { trace_id: livekitTraceId, span_id: livekitSession }, representation: 'original' }] } });
      expect(unauthenticated.status()).toBe(401);
    }, { timeout: 40_000 });

    await test.step('UI: the Pipecat call recording on its root plays to its end', async () => {
      const { spans, drawer } = await openTrace(voiceProject, pipecatTraceId);
      expect(spans.filter(s => s.attachments?.length).map(s => ({ id: s.id, name: s.name,
        attachments: s.attachments!.map(a => [a.reference.occurrence_id, a.status]) })))
        .toStrictEqual([{ id: pipecatRoot, name: PIPECAT_ROOT, attachments: [[pipecatRecording.occurrenceId, 'ready']] }]);
      await playRecording(drawer, pipecatRecording, 'pipecat-player');
    }, { timeout: UI_READY });

    await test.step('UI: enhance the same transport with the worker’s genuine peaks after ordinary playback',async()=>{
        const item=livekitRecording, traceKey=livekitTraceId;
        await expect.poll(()=>probe.pg<{state:string}>(`SELECT d.state FROM tracer_attachmentrecordingderivative d JOIN tracer_attachment a ON a.id=d.attachment_id WHERE a.client_id=$1 AND d.representation='peaks'`,[item.attachmentId]),POLL.ASYNC_JOB).toEqual([{state:'ready'}]);
        const {drawer}=await openTrace(voiceProject,traceKey);
        await drawer.getByText(LIVEKIT_SESSION,{exact:true}).first().click();
        const panel=drawer.getByRole('region',{name:'Conversation',exact:true});
        const slider=panel.getByRole('slider',{name:'Recording position'}), player=panel.locator('audio');
        const play=panel.getByRole('button',{name:'Play recording',exact:true});
        // The first matching response can belong to a fetch the app aborts and repeats, whose
        // body never arrives. Only a finished request has a body to read; read it at once.
        const peakGrant=page.waitForEvent('requestfinished',async request=>{
          const response=await request.response();
          return !!response && exactResolve(voiceProject,item,traceKey,'peaks')(response);
        }).then(async request=>(await request.response())!.json() as Promise<{items:Grant[]}>);
        // The app reads the peaks bytes as a stream. Chromium can report that request as
        // aborted even after the app has drawn the waveform from it, so the test records
        // which paths the app asked for and reads the grant's bytes with a fetch of its own.
        const requested:string[]=[];
        const onRequest=(request:Request)=>{ if (request.method()==='GET') requested.push(new URL(request.url()).pathname); };
        page.on('request',onRequest);
        await drawer.getByRole('button',{name:'Conversation',exact:true}).click();
        const [peak]=(await peakGrant).items;
        await expect(panel.getByTestId('recording-waveform')).toBeVisible();
        page.off('request',onRequest);
        expect(requested).toContain(peak.gateway_path);
        const served=await page.evaluate(async(path:string)=>{
          const r=await fetch(path,{credentials:'same-origin',mode:'same-origin',cache:'no-store',redirect:'error'});
          return {status:r.status, type:r.headers.get('Content-Type'), peaks:r.headers.get('X-Attachment-Peaks'), length:(await r.arrayBuffer()).byteLength};
        },peak.gateway_path!);
        expect(served).toMatchObject({status:200, type:'application/octet-stream'});
        const descriptor=JSON.parse(served.peaks!);
        expect(descriptor.v).toBe(1);
        expect(served.length).toBe(4*descriptor.channels*descriptor.levels.reduce((sum:number,l:{buckets:number})=>sum+l.buckets,0));
        // The waveform shows the recording's shape: tall bars for the bursts, nothing for silence.
        const bars = await panel.getByTestId('recording-waveform').evaluate(svg =>
          [...svg.querySelectorAll('rect')].map(r => [Number(r.getAttribute('x')), Number(r.getAttribute('height'))]));
        expect(bars.length).toBeLessThan(WAVEFORM_BARS);
        // Bar i covers [i, i + 1) slots of the call; judge whole slots kept clear of the
        // codec's short tails at each tone edge.
        const slotMs = DURATION_MS.livekit / WAVEFORM_BARS;
        const slot = (x: number) => Math.floor(x / BAR_SLOT);
        const inside = (i: number, from: number, to: number) => i * slotMs >= from && (i + 1) * slotMs <= to;
        // The silence between the first two tones (1.7–2.5 s) draws nothing once the
        // first tone's decoded tail (to about 1.9 s) has died away.
        expect(bars.filter(([x]) => inside(slot(x), 2100, 2400))).toStrictEqual([]);
        // Inside the 2.5–4.2 s tone every slot has a bar well above the 2 px floor.
        const toneSlots = Array.from({ length: WAVEFORM_BARS }, (_, i) => i).filter(i => inside(i, 2700, 4000));
        expect(toneSlots.length).toBeGreaterThan(10);
        expect(bars.filter(([x, h]) => inside(slot(x), 2700, 4000) && h >= 4).map(([x]) => slot(x))).toStrictEqual(toneSlots);
        // The loudest bar reaches full height (26 of 30).
        expect(Math.max(...bars.map(([, h]) => h))).toBeGreaterThan(25);
        await slider.focus(); await slider.press('ArrowRight'); expect(Number(await slider.inputValue())).toBeGreaterThan(0);
        await slider.press('Home'); await expect(slider).toHaveValue('0');
        // A turn click moves the media itself, not just the slider: load, pause, then seek back.
        await play.click();
        await expect.poll(() => player.evaluate((n:HTMLAudioElement)=>n.readyState>=1 && n.currentTime>0), { timeout: UI_READY }).toBe(true);
        await panel.getByRole('button',{name:'Pause recording',exact:true}).click();
        for (const turn of [TURNS[2], TURNS[1]]) {
          await panel.getByText(turn.content,{exact:true}).click();
          await expect(slider).toHaveValue(String(turn.start / 1000));
          await expect.poll(() => player.evaluate((n:HTMLAudioElement, target:number) =>
            n.paused && !n.seeking && Math.abs(n.currentTime - target) <= 0.05, turn.start / 1000), { timeout: UI_READY }).toBe(true);
        }
        await snapshot('livekit-turn-seek');
        // Slow only the screenshot replay; the duration proof above uses normal speed.
        await player.evaluate((n:HTMLAudioElement)=>{n.defaultPlaybackRate=0.25;n.playbackRate=0.25;});
        // Resumes from the last turn clicked, so require real progress past it.
        const beforeReplay = await player.evaluate((n:HTMLAudioElement)=>n.currentTime);
        await play.click();
        await expect(panel.getByRole('button',{name:'Pause recording'})).toBeVisible();
        await expect.poll(()=>player.evaluate((n:HTMLAudioElement, from:number)=>!n.paused && !n.ended && n.currentTime>from+0.05, beforeReplay),{intervals:[15,25]}).toBe(true);
        await snapshot('waveform-playing');
    },{timeout:POLL.ASYNC_JOB.timeout + UI_READY});

    let traceViewerHeaders: Record<string, string> = {};
    await test.step('UI: the model span shows the image in user message 2', async () => {
      const resolved = page.waitForResponse(isResolve(traceProject), { timeout: UI_READY });
      const { spans, drawer } = await openTrace(traceProject, traceId);
      // Inspect actual trace-detail content before rendering. Placement can still render
      // an image when a URI is wrong; that is not a substitute for this exact assertion.
      expect(spans.filter(s => s.id === llmSpan).map(s => s.input)).toStrictEqual([expectedMessageInput]);
      expect(spans.filter(s => s.id === llmSpan).flatMap(s => s.attachments ?? []).map(a => ({
        occurrence: a.reference.occurrence_id, message: a.reference.message_index ?? null,
        part: a.reference.part_index ?? null, role: a.reference.role ?? null,
      })).sort((a, b) => a.occurrence.localeCompare(b.occurrence)))
        .toStrictEqual(traced.seeded.map(item => ({ occurrence: item.occurrenceId,
          message: item.facts.message_index, part: item.facts.part_index, role: item.facts.role,
        })).sort((a, b) => a.occurrence.localeCompare(b.occurrence)));
      expect(spans.filter(s => s.attachments?.length).map(s => ({ id: s.id,
        attachments: s.attachments!.map(a => [a.reference.occurrence_id, a.status]).sort() })))
        .toStrictEqual([{ id: llmSpan, attachments: traced.seeded.map(item => [item.occurrenceId, 'ready']).sort() }]);
      await drawer.getByText(`e2e.att-llm-${suffix}`, { exact: true }).first().click({ timeout: UI_READY });
      await drawer.getByRole('tab', { name: 'Chat', exact: true }).click({ timeout: UI_READY });
      const message = drawer.locator('div').filter({ hasText: userText }).filter({ has: page.getByLabel('Message images') }).last();
      const inline = message.getByLabel('Message images').getByRole('img');
      await expect(inline).toHaveCount(1, { timeout: UI_READY });
      await expect(inline).toHaveAttribute('alt', 'Input · message 2 · part 2 image');
      await expect.poll(() => inline.evaluate((img: HTMLImageElement) => [img.complete, img.naturalWidth, img.naturalHeight]),
        { timeout: UI_READY }).toStrictEqual([true, 8, 6]);
      await expect(drawer.getByLabel('Message images').getByRole('img')).toHaveCount(1);
      traceViewerHeaders = await browserResolveHeaders(await resolved, E2E.attachmentsAppUrl);
      await snapshot('inline-image');
    }, { timeout: UI_READY });

    await test.step('UI: the span lists exactly the WAV and the download-only PDF', async () => {
      const drawer = page.locator('.MuiDrawer-paper:visible').filter({ has: page.getByText(traceId, { exact: true }) });
      const listed = drawer.getByLabel('Span attachments');
      // The WAV lives only in Attributes. The remaining attachment list contains just the PDF.
      await expect(listed.getByRole('button')).toHaveText(['Download'], { timeout: UI_READY });
      await expect(listed.getByText('Preview unavailable · download to inspect', { exact: true })).toHaveCount(1);
      await expect(listed.getByRole('img')).toHaveCount(0);
      await expect(drawer.locator('iframe, embed, object')).toHaveCount(0);
      const resolved=page.waitForResponse(exactResolve(traceProject,audio,traceId,'playable'));
      const clip=drawer.getByRole('button',{name:'Play clip: turn.audio',exact:true});
      await expect(clip).toHaveCount(1);
      await clip.scrollIntoViewIfNeeded(); await snapshot('attribute-clip');
      await clip.click();
      expect((await (await resolved).json()).items.map((g:Grant)=>[g.occurrence_id,g.status])).toStrictEqual([[audio.occurrenceId,'ready']]);
      const player = drawer.getByLabel('Clip: turn.audio').and(drawer.locator('audio'));
      await expect(listed.locator('audio')).toHaveCount(0);
      await expect(player).toHaveCount(1);
      await expect.poll(() => player.evaluate((node: HTMLAudioElement) => [node.readyState >= 1, Math.round(node.duration * 10)]),
        { timeout: UI_READY }).toStrictEqual([true, 5]);
      await expect.poll(()=>player.evaluate((n:HTMLAudioElement)=>n.played.length>0 && n.played.end(n.played.length-1)>0)).toBe(true);
      const downloading = page.waitForEvent('download', { timeout: UI_READY });
      await listed.getByRole('button', { name: 'Download Input · message 2 · part 3 PDF' }).click();
      const download = await downloading;
      // The gateway's `Content-Disposition: attachment; filename="document.pdf"`
      // (tracer/services/attachments/playback.py SERVED) wins over the link's name.
      expect(download.suggestedFilename()).toBe('document.pdf');
      const saved = await download.path();
      expect(sha256(readFileSync(saved!))).toBe(sha256(document.bytes));
      await testInfo.attach('span-attachments', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: UI_READY });

    await test.step('API: all five originals match the seed ledger; attachment UUID is not an occurrence', async () => {
      for (const item of allSeeded) {
        const headers = item.facts.project_id === voiceProject ? viewerHeaders : traceViewerHeaders;
        const resolved = await viewer.post(gateway(F01.resolve(item.facts.project_id)), { headers, data: { items: [{
          occurrence_id: item.occurrenceId, parent: { trace_id: item.facts.trace_id, span_id: item.facts.span_id },
          representation: 'original',
        }] } });
        expect(resolved.status()).toBe(200);
        const grants = (await resolved.json() as { items: Grant[] }).items;
        expect(grants.map(g => [g.occurrence_id, g.status])).toStrictEqual([[item.occurrenceId, 'ready']]);
        expect(gatewayIds(grants[0].gateway_path!).slice(0, 2)).toStrictEqual([headers[MEDIA_SESSION_HEADER], item.occurrenceId]);
        const original = await viewer.get(gateway(grants[0].gateway_path!));
        const bytes = Buffer.from(await original.body());
        expect([original.status(), original.headers()['content-type'], original.headers()['content-length'], bytes.length])
          .toStrictEqual([200, item.facts.verified_mime_type, item.facts.verified_byte_length, item.bytes.length]);
        expect(sha256(bytes)).toBe(DIAGNOSTIC === 'body-digest' && item === image ? '0'.repeat(64) : item.facts.verified_sha256);
      }
      // Known authorized asset, same real viewer/session/scope/parent. Only the identity
      // namespace is wrong; a random unknown UUID would not detect attachment-ID fallback.
      const wrongId = DIAGNOSTIC === 'authorized-occurrence-negative' ? image.occurrenceId : image.attachmentId;
      const wrongOccurrence = await viewer.post(gateway(F01.resolve(traceProject)), { headers: traceViewerHeaders, data: { items: [{
        occurrence_id: wrongId, parent: { trace_id: traceId, span_id: llmSpan }, representation: 'original',
      }] } });
      expect(wrongOccurrence.status()).toBe(200);
      const denied = (await wrongOccurrence.json() as { items: Grant[] }).items;
      expect(denied.map(g => [g.occurrence_id, g.status])).toStrictEqual([[wrongId, 'not_found']]);
      expect(denied[0].gateway_path).toBeUndefined();
    }, { timeout: 40_000 });

    // dashboard.jsx VoiceFullPage -> VoiceDetailDrawerV2 -> AudioPlayerCustom
    // selects RecordingAttachmentPlayer from the authorized recording_attachment.
    // SDK projects do not need a simulator-only Voice list to open this route.
    const voiceHeaders: Record<string, Record<string, string>> = {};
    for (const [callId, item, label] of [
      [livekitTraceId, livekitRecording, 'livekit'], [pipecatTraceId, pipecatRecording, 'pipecat'],
    ] as const) {
      const minPlayedMs = label === 'livekit' ? DURATION_MS.livekit - 300 : 150;
      await test.step(`UI: ${label} Attachment recording plays on the dedicated Voice page`, async () => {
        const detail = page.waitForResponse(r => new URL(r.url()).pathname === VOICE_DETAIL
          && new URL(r.url()).searchParams.get('trace_id') === callId, { timeout: UI_READY });
        const resolved = page.waitForResponse(isResolve(voiceProject), { timeout: UI_READY });
        await page.goto(`${E2E.attachmentsAppUrl}/dashboard/observe/${voiceProject}/voice/${callId}`);
        expect((await detail).status()).toBe(200);
        const recording = page.getByLabel('Attachment recording', { exact: true });
        await expect(recording).toBeVisible({ timeout: UI_READY });
        const resolvedResponse = await resolved;
        const projection = await resolvedResponse.json() as { items: Grant[] };
        expect(projection.items.map(g => [g.occurrence_id, g.status]))
          .toStrictEqual([[item.occurrenceId, 'ready']]);
        // Capture this operation's exact identity, not whichever exchange completed
        // last. The later Pipecat page must not invalidate LiveKit's matching grant.
        voiceHeaders[label] = await browserResolveHeaders(resolvedResponse, E2E.attachmentsAppUrl);
        const player = recording.locator('audio');
        await expect(player).toHaveCount(1, { timeout: UI_READY });
        // StreamingPlayback deliberately does not fetch media until Play.
        await recording.getByRole('button', { name: 'Play recording', exact: true }).click({ timeout: UI_READY });
        await expect.poll(() => player.evaluate((node: HTMLAudioElement) => node.readyState >= 1),
          { timeout: UI_READY }).toBe(true);
        await expect.poll(() => player.evaluate(endedAfter, minPlayedMs), { timeout: UI_READY })
          .toStrictEqual([true, true]);
        await testInfo.attach(`${label}-voice-player`, { body: await page.screenshot(), contentType: 'image/png' });
      }, { timeout: UI_READY + 15_000 });
    }

    await test.step('API: deleting the LiveKit session denies its media but preserves Pipecat', async () => {
      const sessions = (traceKey: string) => readAttachmentSessions(probe, voiceProject, traceKey);
      const livekitSessions = await sessions(livekitTraceId), pipecatSessions = await sessions(pipecatTraceId);
      expect(livekitSessions).toHaveLength(1);
      expect(pipecatSessions).toHaveLength(1);
      const livekitSessionId = livekitSessions[0].session_id, pipecatSessionId = pipecatSessions[0].session_id;
      expect(livekitSessionId).toMatch(/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/);
      expect(pipecatSessionId).toMatch(/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/);
      expect(livekitSessionId).not.toBe(pipecatSessionId);
      expect(await probe.pg<{ id: string }>('SELECT id::text FROM tracer_trace WHERE id = $1', [livekitTraceId]))
        .toStrictEqual([]);
      await testInfo.attach('deleted-session', { contentType: 'application/json', body: JSON.stringify({
        livekitSessionId, pipecatSessionId, skipDelete: SKIP_DELETE, pgTraceRows: 0,
      }) });
      // Renew using the exact handle/bearer/scope captured from LiveKit's Voice
      // resolve, even though Pipecat subsequently loaded another page. Keep that
      // operation's matching cookie and unexpired grant unchanged across deletion.
      const deletionHeaders = voiceHeaders.livekit;
      const fresh = await resolveAs(deletionHeaders, livekitRecording, livekitTraceId);
      expect(fresh.status()).toBe(200);
      const [current] = (await fresh.json() as { items: Grant[] }).items;
      expect([current.occurrence_id, current.status]).toStrictEqual([livekitRecording.occurrenceId, 'ready']);
      const path = current.gateway_path!;
      expect(gatewayIds(path).slice(0, 2))
        .toStrictEqual([deletionHeaders[MEDIA_SESSION_HEADER], livekitRecording.occurrenceId]);
      const beforeRange = await viewer.get(gateway(path), { headers: { Range: 'bytes=0-3' } });
      const beforeHead = await viewer.head(gateway(path));
      expect([beforeRange.status(), beforeHead.status()]).toStrictEqual([206, 200]);
      const grantExpiry = Date.parse(current.expires_at!);
      // playback.py grants live for 60 s. Denial must precede their expiry;
      // only the independent PG cleanup poll may use the full ASYNC_JOB budget.
      expect(grantExpiry - Date.now()).toBeGreaterThan(5_000);
      // playback.py COOKIE_NAME, scoped to this session's own gateway path. Never
      // attach or print the credential value.
      const sessionCookie = async () => (await page.context().cookies(gateway(path)))
        .find(cookie => cookie.name === 'fi_media_session_v2')?.value;
      const cookieBefore = await sessionCookie();
      expect(Boolean(cookieBefore)).toBe(true);
      if (!SKIP_DELETE) {
        // The attachment gateway proxies media routes, not the general session API.
        const deleted = await viewer.delete(`${E2E.apiUrl}${SESSION(livekitSessionId)}`, { headers: deletionHeaders });
        expect(deleted.status(), await deleted.text()).toBe(204);
      }
      // Immediate read denial is separate from the bounded tombstone cleanup poll.
      const denied = await resolveAs(deletionHeaders, livekitRecording, livekitTraceId);
      expect(denied.status()).toBe(200);
      expect((await denied.json() as { items: Grant[] }).items.map(g => [g.occurrence_id, g.status]))
        .toStrictEqual([[livekitRecording.occurrenceId, 'not_found']]);
      expect((await viewer.get(gateway(path), { headers: { Range: 'bytes=0-3' } })).status()).toBe(404);
      expect((await viewer.head(gateway(path))).status()).toBe(404);
      expect(Date.now()).toBeLessThan(grantExpiry);
      expect((await sessionCookie()) === cookieBefore, 'Deletion must not exchange the media session').toBe(true);
      await expect(async () => {
        const after = await readAll();
        expect(after.map(row => [row.occurrence, row.deleted]).sort())
          .toStrictEqual(allSeeded.map(item => [item.occurrenceId, item === livekitRecording]).sort());
        assertImmutableAttachmentFacts(beforeDeletion, after);
        assertReadyAttachmentOccurrences(after.filter(row => row.occurrence !== livekitRecording.occurrenceId),
          allSeeded.filter(item => item !== livekitRecording).map(item => item.facts));
      }).toPass(POLL.ASYNC_JOB);
      const survivor = await resolveAs(voiceHeaders.pipecat, pipecatRecording, pipecatTraceId);
      expect(survivor.status()).toBe(200);
      const [remaining] = (await survivor.json() as { items: Grant[] }).items;
      expect([remaining.occurrence_id, remaining.status]).toStrictEqual([pipecatRecording.occurrenceId, 'ready']);
      expect(gatewayIds(remaining.gateway_path!).slice(0, 2))
        .toStrictEqual([voiceHeaders.pipecat[MEDIA_SESSION_HEADER], pipecatRecording.occurrenceId]);
      const survivorBytes = await viewer.get(gateway(remaining.gateway_path!));
      expect(survivorBytes.status()).toBe(200);
      expect(sha256(Buffer.from(await survivorBytes.body()))).toBe(sha256(RECORDING_OGG));
      expect(survivorBytes.headers()['content-length']).toBe(pipecatRecording.facts.verified_byte_length);
    }, { timeout: 40_000 + POLL.ASYNC_JOB.timeout });

    await test.step('API: every media request the page made went through the gateway (zero legacy requests)', async () => {
      expect(media.every(path => path.startsWith(GATEWAY_PREFIX)), JSON.stringify(media)).toBe(true);
      expect([...new Set(media.map(path => gatewayIds(path)[1]))].sort())
        .toStrictEqual([livekitRecording.occurrenceId, pipecatRecording.occurrenceId, audio.occurrenceId].sort());
    });
  } finally {
    await api.dispose();
    await anonymous.dispose();
  }
});

// -------------------------------------------------------------------------------------------------
// FILM: a slow, captioned walkthrough of the attachment surfaces, recorded through this file's video
// setting. Throwaway (film branch, never merged). It carries no tag and no annotation, so the flow
// catalog ignores it; it must still end passed, so every scene catches its own failure.
// -------------------------------------------------------------------------------------------------

type Rgb = [number, number, number];
type FilmItem = Media & { parentSpanId: string; initOnly?: boolean;
  recording?: { recording_id: string; segment_index: number } };
type FilmSeeded = FilmItem & { attachmentId: string; occurrenceId: string };
type FilmUpload = { session: { capture_session_id: string; correlation_nonce: string }; seeded: FilmSeeded[]; failed: string[] };
type FilmResult = { scene: string; ok: boolean; atSec: number; error?: string };
type FilmOptional = {
  outImage: FilmSeeded | null; outAudio: FilmSeeded | null; outVideo: FilmSeeded | null; fallback: FilmSeeded | null;
  screensHex: string | null; screens: FilmSeeded[];
  statesHex: string | null; pendingImage: FilmSeeded | null; pendingClip: FilmSeeded | null; segment: FilmSeeded | null;
  callCHex: string | null; callCItem: FilmSeeded | null; callDHex: string | null; callDItems: FilmSeeded[];
  voicemailHex: string | null; voicemail: FilmSeeded | null;
};

/** The only error allowed to fail the film: a frame showed an off-route page or forbidden text. */
class FilmGuardTrip extends Error {}
// Labels of key views plus the run's own identifiers: the actor's "E2E w<N>" name and e2e-... email,
// the voice flow's e2e-att-* projects, the localhost origin. `\be2e\b` (not a bare `e2e-`) so a dashed
// hex id that happens to contain "e2e-" mid-group cannot trip it.
const FILM_FORBIDDEN = /API key|API_KEY|Secret|Environment variables|\be2e\b|@futureagi\.com|localhost|Bearer\s/i;
const FILM_CAPTION_BANNED = /\b(e2e|test|fixture|localhost|CI)\b/i;
const FILM_TITLE = 'Media attachments on traces';
const FILM_SUBTITLE = 'Recordings, images, clips, documents and screenshots, shown where the agent used them.';
const FILM_FOOT = 'Sample data: calls use synthetic tones and sample transcripts.\n'
  + 'This screen recording has no sound; playback shows as the moving position and waveform.';
const FILM_SYSTEM = 'You are a shopping assistant. Answer from the photo and the size chart.';
const FILM_USER_TEXT = 'Is this jacket available in blue? Photo and size chart attached.';
const FILM_DESCRIPTION = 'The photo shows an olive jacket. The size chart lists it in navy blue, sizes S to XL.';
const FILM_REPLY = 'Yes, it comes in navy blue in sizes S to XL.';

function present<T>(value: T | null): value is T { return value !== null; }

/** First line only; ApiError embeds the response body after its path, so keep status and path. */
function filmErrorLine(e: unknown): string {
  const line = (e instanceof Error ? e.message : String(e)).split('\n')[0];
  return line.replace(/^(API \d{3} on \S+?):\s.*$/, '$1').replace(/Bearer\s+\S+/g, 'Bearer [redacted]').slice(0, 300);
}

const CARD_ESCAPES: Record<string, string> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
const escCard = (value: string) => value.replace(/[&<>"]/g, c => CARD_ESCAPES[c] ?? c);
/** The demo title card (e2e/demo/overlay.ts cardHtml), copied so this file stays import-free and strict. */
function filmCardHtml(title: string, subtitle: string, foot: string): string {
  return `<!doctype html><html><head><meta charset="utf-8"><title>${escCard(title)}</title><style>
  html,body{margin:0;height:100%;background:#0f0f17;color:#fff;font-family:Inter,-apple-system,"Segoe UI",Roboto,sans-serif}
  .wrap{height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:22px;text-align:center}
  .badge{font-size:15px;letter-spacing:2px;text-transform:uppercase;color:#a99bff;font-weight:700}
  h1{margin:0;font-size:56px;font-weight:700;letter-spacing:-.5px}
  p{margin:0;font-size:22px;color:#c9c9d6;max-width:900px;line-height:1.5}
  .foot{position:fixed;left:0;right:0;bottom:40px;text-align:center;font-size:17px;color:#a2a2b8;line-height:1.6}
  .bar{width:120px;height:4px;border-radius:4px;background:linear-gradient(90deg,#7c5cff,#3fd0c9)}
  </style></head><body><div class="wrap"><div class="badge">Future AGI</div><h1>${escCard(title)}</h1><div class="bar"></div><p>${escCard(subtitle)}</p></div>
  <div class="foot">${foot.split('\n').map(escCard).join('<br>')}</div></body></html>`;
}

/** Init script: the demo cursor ring (overlay.ts overlayInit without its placeholder probe). */
function filmCursorInit() {
  const install = () => {
    if (document.getElementById('__demo_cursor')) return;
    const style = document.createElement('style');
    style.textContent = '#__demo_cursor{position:fixed;left:-100px;top:-100px;width:26px;height:26px;margin:-13px 0 0 -13px;'
      + 'border-radius:50%;background:rgba(124,92,255,.28);border:2px solid rgba(124,92,255,.95);z-index:2147483647;'
      + 'pointer-events:none;transition:transform .15s ease, background .15s ease;box-shadow:0 0 0 4px rgba(124,92,255,.12)}'
      + '#__demo_cursor.down{transform:scale(.7);background:rgba(124,92,255,.55)}';
    document.documentElement.appendChild(style);
    const cur = document.createElement('div');
    cur.id = '__demo_cursor';
    document.documentElement.appendChild(cur);
    try {
      const pos = sessionStorage.getItem('__demo_cursor');
      if (pos) { const xy = JSON.parse(pos) as number[]; cur.style.left = `${xy[0]}px`; cur.style.top = `${xy[1]}px`; }
    } catch { /* storage unavailable */ }
    window.addEventListener('mousemove', (e) => {
      cur.style.left = `${e.clientX}px`; cur.style.top = `${e.clientY}px`;
      try { sessionStorage.setItem('__demo_cursor', JSON.stringify([e.clientX, e.clientY])); } catch { /* ignore */ }
    }, true);
    window.addEventListener('mousedown', () => cur.classList.add('down'), true);
    window.addEventListener('mouseup', () => cur.classList.remove('down'), true);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', install);
  else install();
}

/** Init script: a one-line caption band below the product UI; its text survives navigations. */
function filmCaptionInit() {
  const install = () => {
    if (document.getElementById('__film_caption')) return;
    const band = document.createElement('div');
    band.id = '__film_caption';
    band.setAttribute('style', ['position:fixed', 'left:0', 'right:0', 'bottom:0', 'height:52px', 'display:flex',
      'align-items:center', 'justify-content:center', 'background:rgba(15,15,23,.86)', 'color:#fff',
      "font:500 19px Inter,-apple-system,'Segoe UI',Roboto,sans-serif", 'z-index:2147483646',
      'pointer-events:none', 'letter-spacing:.2px'].join(';'));
    let text = '';
    try { text = sessionStorage.getItem('__film_caption') || ''; } catch { text = ''; }
    band.textContent = text;
    band.style.display = text ? 'flex' : 'none';
    document.documentElement.appendChild(band);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', install);
  else install();
}

/** A PNG chunk with its CRC, as png() builds them. */
const pngChunk = (type: string, body: Buffer) => {
  const len = Buffer.alloc(4); len.writeUInt32BE(body.length);
  const typed = Buffer.concat([Buffer.from(type, 'ascii'), body]);
  const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(typed) >>> 0);
  return Buffer.concat([len, typed, crc]);
};

/** An RGB PNG (filter 0 on every row) painted pixel by pixel. */
function canvasPng(width: number, height: number, paint: (x: number, y: number) => Rgb): Buffer {
  const ihdr = Buffer.alloc(13); ihdr.writeUInt32BE(width, 0); ihdr.writeUInt32BE(height, 4); ihdr.set([8, 2, 0, 0, 0], 8);
  const stride = 1 + width * 3;
  const raw = Buffer.alloc(height * stride);
  for (let y = 0; y < height; y += 1) {
    raw[y * stride] = 0;
    for (let x = 0; x < width; x += 1) {
      const [r, g, b] = paint(x, y);
      const at = y * stride + 1 + x * 3;
      raw[at] = r; raw[at + 1] = g; raw[at + 2] = b;
    }
  }
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), pngChunk('IHDR', ihdr),
    pngChunk('IDAT', deflateSync(raw)), pngChunk('IEND', Buffer.alloc(0))]);
}

const clampByte = (v: number) => Math.max(0, Math.min(255, Math.round(v)));
function mixRgb(a: Rgb, b: Rgb, t: number): Rgb {
  const k = Math.max(0, Math.min(1, t));
  return [clampByte(a[0] + (b[0] - a[0]) * k), clampByte(a[1] + (b[1] - a[1]) * k), clampByte(a[2] + (b[2] - a[2]) * k)];
}
const inCircle = (x: number, y: number, cx: number, cy: number, r: number) => (x - cx) ** 2 + (y - cy) ** 2 <= r * r;
function inRoundRect(x: number, y: number, x0: number, y0: number, x1: number, y1: number, r: number): boolean {
  if (x < x0 || x > x1 || y < y0 || y > y1) return false;
  return inCircle(x, y, Math.min(Math.max(x, x0 + r), x1 - r), Math.min(Math.max(y, y0 + r), y1 - r), r);
}

/** 640x400: an olive jacket on a soft background, with three colour swatches. */
function productPhoto(x: number, y: number): Rgb {
  const bg = mixRgb([238, 241, 247], [212, 220, 234], y / 400);
  if (inCircle(x, y, 470, 362, 15)) return [32, 52, 112];
  if (inCircle(x, y, 520, 362, 15)) return [168, 48, 52];
  if (inCircle(x, y, 570, 362, 15)) return [118, 122, 128];
  if (inCircle(x, y, 320, 80, 30)) return bg;
  if (x >= 318 && x <= 322 && y >= 104 && y <= 318) return [214, 208, 186];
  if (inRoundRect(x, y, 230, 80, 410, 330, 26)) return mixRgb([112, 124, 70], [86, 96, 52], (y - 80) / 250);
  if (inRoundRect(x, y, 176, 96, 236, 300, 20) || inRoundRect(x, y, 404, 96, 464, 300, 20)) return [98, 110, 60];
  if (inRoundRect(x, y, 220, 336, 420, 346, 5)) return [196, 202, 214];
  return bg;
}

/** 800x500: the navy version of the jacket on a warm background, with a price tag. */
function outputImage(x: number, y: number): Rgb {
  const bg = mixRgb([251, 245, 234], [238, 224, 204], y / 500);
  if (inRoundRect(x, y, 560, 60, 700, 110, 12)) return [242, 178, 64];
  if (inCircle(x, y, 400, 88, 34)) return bg;
  if (x >= 398 && x <= 402 && y >= 116 && y <= 410) return [196, 200, 214];
  if (inRoundRect(x, y, 290, 84, 510, 420, 30)) return mixRgb([38, 60, 124], [26, 42, 92], (y - 84) / 336);
  if (inRoundRect(x, y, 226, 104, 298, 380, 24) || inRoundRect(x, y, 502, 104, 574, 380, 24)) return [32, 52, 108];
  if (inRoundRect(x, y, 280, 428, 520, 440, 6)) return [214, 200, 180];
  return bg;
}

const STEP_ACCENTS: Rgb[] = [[124, 92, 255], [63, 178, 171], [232, 120, 40]];
const STEP_FOCUS: [number, number, number, number][] = [[56, 116, 254, 324], [76, 48, 884, 84], [486, 346, 684, 554]];
/** 960x600: a painted store page (not a real site) with an orange box on the step's target. */
function mockScreen(step: number): (x: number, y: number) => Rgb {
  const accent = STEP_ACCENTS[step % 3];
  const [fx0, fy0, fx1, fy1] = STEP_FOCUS[step % 3];
  return (x: number, y: number): Rgb => {
    if (x >= fx0 && x <= fx1 && y >= fy0 && y <= fy1 && (x < fx0 + 4 || x > fx1 - 4 || y < fy0 + 4 || y > fy1 - 4))
      return [255, 140, 0];
    if (y < 40) {
      if (inCircle(x, y, 20, 20, 6)) return [255, 95, 87];
      if (inCircle(x, y, 40, 20, 6)) return [254, 188, 46];
      if (inCircle(x, y, 60, 20, 6)) return [40, 200, 64];
      return [36, 36, 46];
    }
    if (y < 46) return accent;
    if (inRoundRect(x, y, 80, 52, 880, 80, 14)) return x < 120 ? accent : [236, 238, 244];
    for (let col = 0; col < 4; col += 1) {
      for (let row = 0; row < 2; row += 1) {
        const x0 = 60 + col * 215, y0 = 120 + row * 230;
        if (x < x0 || x > x0 + 190 || y < y0 || y > y0 + 200) continue;
        if (x === x0 || x === x0 + 190 || y === y0 || y === y0 + 200) return [220, 222, 230];
        if (y < y0 + 120) return mixRgb([226, 232, 244], [200, 210, 230], (col + row) / 4);
        if (y > y0 + 140 && y < y0 + 150 && x < x0 + 150) return [120, 124, 140];
        if (y > y0 + 165 && y < y0 + 185 && x > x0 + 110 && x < x0 + 180) return accent;
        return [255, 255, 255];
      }
    }
    return [248, 248, 251];
  };
}

/** 16 kHz mono PCM (header as wav()): a short melody, equal slices per note, 15 ms fades. */
function toneWav(seconds: number, notes: readonly number[]): Buffer {
  const rate = 16_000, frames = Math.round(rate * seconds), data = Buffer.alloc(frames * 2);
  const slice = Math.floor(frames / notes.length), fade = Math.round(rate * 0.015);
  for (let i = 0; i < frames; i += 1) {
    const n = Math.min(notes.length - 1, Math.floor(i / slice)), k = i - n * slice;
    const envelope = Math.max(0, Math.min(1, k / fade, (slice - k) / fade));
    data.writeInt16LE(Math.round(8000 * envelope * Math.sin(2 * Math.PI * notes[n] * i / rate)), i * 2);
  }
  const header = Buffer.alloc(44);
  header.write('RIFF', 0); header.writeUInt32LE(36 + data.length, 4); header.write('WAVE', 8);
  header.write('fmt ', 12); header.writeUInt32LE(16, 16); header.writeUInt16LE(1, 20); header.writeUInt16LE(1, 22);
  header.writeUInt32LE(rate, 24); header.writeUInt32LE(rate * 2, 28); header.writeUInt16LE(2, 32); header.writeUInt16LE(16, 34);
  header.write('data', 36); header.writeUInt32LE(data.length, 40);
  return Buffer.concat([header, data]);
}

const filmRecording = (bytes: Buffer) => ({ bytes, mime: 'audio/ogg', modality: 'audio', direction: 'mixed' as const,
  purpose: 'conversation_recording' });
const filmResource = (projectName: string) => ({ attributes: [str('project_name', projectName), str('project_type', 'observe')] });
const filmNs = (ms: number) => String(BigInt(Math.round(ms)) * 1_000_000n);
/** A span timed in ms after `base` (epoch ms). */
function spanAt(traceId: string, spanId: string, name: string, base: number, from: number, to: number,
  attributes: OtlpKeyValue[], parentSpanId?: string): OtlpSpan {
  return { traceId, spanId, name, kind: 1, startTimeUnixNano: filmNs(base + from), endTimeUnixNano: filmNs(base + to),
    ...(parentSpanId ? { parentSpanId } : {}), attributes };
}

// Upload admission (futureagi/tracer/services/attachments). Every refusal is 429 {"code":"throttled"} with
// Retry-After: 1 (tracer/views/attachments.py error_response), from one of two checks on init:
// - uploads.py initialize -> capacity_db.count_attempt: per one-minute window, 30 attempts per global shard,
//   240 per organization, 120 per project (capacity.py *_ATTEMPTS_PER_MINUTE); refused attempts count too,
//   and validation of each upload also counts one (validation.py).
// - uploads.py initialize -> capacity_db.reserve_locked: 4 transfer slots per global shard (16 shards, shared
//   by the whole deployment; the shard is drawn from the server-made upload id), 32 per organization and 16
//   per project (capacity.py UPLOAD_SHARD_CAP / ORGANIZATION_CAP / PROJECT_CAP), each held 30 min + 15 s
//   after admission even once ready (DEPLOY.md). A refused init rolls back, so a retry draws a new shard.
// Nothing is per user, and none of it is configured by the e2e stack. So: short waits first (a new shard
// draw), then waits that outlast a whole attempt window.
type FilmResponse = Awaited<ReturnType<APIRequestContext['post']>>;
type FilmThrottle = { waitedMs: number; retries: number };
const FILM_THROTTLE_WAITS_MS = [1_000, 2_000, 4_000, 8_000, 15_000, 30_000, 61_000] as const;
// All throttle waits of one film attempt together: seeding (normally ~2 min) stays under 8 minutes.
const FILM_THROTTLE_BUDGET_MS = 240_000;
// Between two uploads of one batch, so the film's own attempts never bunch up.
const FILM_UPLOAD_PACE_MS = 400;
// bootstrap.py CAPABILITY_SECONDS = 300: PUT and complete retries stop well inside the write capability.
const FILM_CAPABILITY_MS = 240_000;

const filmSleep = (ms: number) => new Promise<void>(resolve => { setTimeout(resolve, ms); });
/** Retry-After in whole seconds when it is a plain small number, else null. */
function filmRetryAfter(res: FilmResponse): number | null {
  const raw = res.headers()['retry-after'] ?? '';
  return /^\d{1,4}$/.test(raw) ? Number(raw) : null;
}
/** A throttle refusal: HTTP 429, or an error body whose F01 code is throttled. The body is read only on
 * an error status (a successful init body carries the write capability) and is never kept. */
async function filmThrottled(res: FilmResponse): Promise<boolean> {
  if (res.status() === 429) return true;
  if (res.status() < 400) return false;
  const body = await res.json().catch(() => null) as { code?: unknown } | null;
  return body?.code === 'throttled';
}
/** Sends, and on a throttle refusal waits (Retry-After or the schedule, whichever is longer) and sends
 * again, within the shared budget and before `until`. Returns the last response. */
async function filmSend(throttle: FilmThrottle, send: () => Promise<FilmResponse>,
  until = Number.POSITIVE_INFINITY): Promise<FilmResponse> {
  for (let attempt = 0; ; attempt += 1) {
    const res = await send();
    if (attempt >= FILM_THROTTLE_WAITS_MS.length || !(await filmThrottled(res))) return res;
    const wait = Math.max(FILM_THROTTLE_WAITS_MS[attempt], Math.min(filmRetryAfter(res) ?? 0, 120) * 1000);
    if (throttle.waitedMs + wait > FILM_THROTTLE_BUDGET_MS || Date.now() + wait > until) return res;
    throttle.waitedMs += wait;
    throttle.retries += 1;
    await filmSleep(wait);
  }
}
/** "init 429 retry-after 1 after 3 retries": the call, its status, the server's hint and our retries. */
function filmRefusal(call: string, res: FilmResponse, retries: number): string {
  const hint = filmRetryAfter(res);
  return `${call} ${res.status()}${hint === null ? '' : ` retry-after ${hint}`}${retries ? ` after ${retries} retries` : ''}`;
}

/** carriers() for film items, which keep no seed facts: the same four OTLP attributes. */
function filmCarriers(session: FilmUpload['session'], items: FilmSeeded[]): OtlpKeyValue[] {
  return [
    { key: 'fi.attachment.schema_version', value: { intValue: '1' } },
    str('fi.attachment.refs', JSON.stringify(items.map(item => ({
      attachment_id: item.attachmentId, occurrence_id: item.occurrenceId, direction: item.direction,
      modality: item.modality, mime_type: item.mime, purpose: item.purpose, ...(item.placement ?? {}),
    })))),
    str('fi.attachment.capture_session_id', session.capture_session_id),
    str('fi.attachment.correlation_nonce', session.correlation_nonce),
  ];
}

/** A non-asserting upload(): per-item failures are collected as call, status and retry counts only. Never
 * a response body, header value other than Retry-After, or the write capability (the init response
 * carries it). `initOnly` skips PUT and complete. Throttle refusals are retried through filmSend. */
async function tryUpload(api: APIRequestContext, actor: TestActor, projectName: string, projectId: string,
  traceHex: string, items: FilmItem[], throttle: FilmThrottle): Promise<FilmUpload> {
  const keys = { 'X-Api-Key': actor.apiKey, 'X-Secret-Key': actor.secretKey };
  const session = { capture_session_id: randomUUID(), correlation_nonce: randomUUID() };
  const bootKey = randomUUID();
  let retries = throttle.retries;
  const boot = await filmSend(throttle, () => api.post(F01.session, {
    headers: { ...keys, 'Idempotency-Key': bootKey },
    data: { schema_versions: [1], project_name: projectName, project_type: 'observe', ...session },
  }));
  if (boot.status() !== 200) throw new Error(filmRefusal('boot', boot, throttle.retries - retries));
  const booted = await boot.json() as { scope?: { project_id?: string }; policy?: { version?: string; enabled?: boolean } };
  const version = booted.policy?.version;
  if (booted.scope?.project_id !== projectId || booted.policy?.enabled !== true || typeof version !== 'string')
    throw new Error('boot scope or policy');
  const seeded: FilmSeeded[] = [], failed: string[] = [];
  for (let i = 0; i < items.length; i += 1) {
    const item = items[i];
    if (i > 0) await filmSleep(FILM_UPLOAD_PACE_MS);
    const ids = { attachment_id: randomUUID(), occurrence_id: randomUUID() };
    try {
      // One key per call, kept across its retries: a refused init created nothing, and a replay of one
      // that did is answered from the same upload.
      const initKey = randomUUID();
      retries = throttle.retries;
      const init = await filmSend(throttle, () => api.post(F01.uploads(projectId), {
        headers: { ...keys, 'Idempotency-Key': initKey },
        data: {
          schema_version: 1, ...ids,
          association: { ...session, parent: { trace_id: traceHex, span_id: item.parentSpanId } },
          policy_version: version, deletion_generation: DELETION_GENERATION,
          mime_type: item.mime, modality: item.modality, direction: item.direction, source_kind: 'Bytes',
          purpose: item.purpose, declared_bytes: item.bytes.length,
          ...(item.placement ? { message_index: item.placement.message_index, part_index: item.placement.part_index } : {}),
          ...(item.recording ?? {}),
        },
      }));
      if (init.status() !== 201) throw new Error(filmRefusal('init', init, throttle.retries - retries));
      const until = Date.now() + FILM_CAPABILITY_MS;
      const created = await init.json() as { upload_id: string; write_capability: string };
      if (!item.initOnly) {
        const bearer = { Authorization: `Bearer ${created.write_capability}` };
        retries = throttle.retries;
        const put = await filmSend(throttle, () => api.put(F01.content(projectId, created.upload_id), {
          headers: { ...bearer, 'Content-Type': 'application/octet-stream' }, data: item.bytes,
        }), until);
        if (put.status() !== 200) throw new Error(filmRefusal('put', put, throttle.retries - retries));
        const doneKey = randomUUID();
        retries = throttle.retries;
        const done = await filmSend(throttle, () => api.post(F01.complete(projectId, created.upload_id), {
          headers: { ...bearer, 'Idempotency-Key': doneKey },
          data: { policy_version: version, deletion_generation: DELETION_GENERATION },
        }), until);
        if (done.status() !== 202) throw new Error(filmRefusal('complete', done, throttle.retries - retries));
      }
      seeded.push({ ...item, attachmentId: ids.attachment_id, occurrenceId: ids.occurrence_id });
    } catch (e) {
      failed.push(`${item.name}: ${filmErrorLine(e).slice(0, 120)}`);
    }
  }
  return { session, seeded, failed };
}

test('FILM: trace media attachments walkthrough', async ({ page, actor, probe }, testInfo) => {
  const filmStartMs = Date.now();
  // Core seed 90 s + core ready 120 s + optional uploads 60 s + throttle waits up to 240 s + optional
  // ready 90 s + voice projection 2 x 60 s + peaks 60 s + 12 scenes at up to 90 s each + holds: inside 34 minutes.
  test.setTimeout(2_040_000);
  page.setDefaultTimeout(30_000);
  await page.addInitScript(filmCursorInit);
  await page.addInitScript(filmCaptionInit);

  const results: FilmResult[] = [];
  const throttle: FilmThrottle = { waitedMs: 0, retries: 0 };
  const chapters: { firstAppFrameSec: number | null } = { firstAppFrameSec: null };
  const sinceStart = () => Math.round((Date.now() - filmStartMs) / 100) / 10;
  const markFirstFrame = () => { if (chapters.firstAppFrameSec === null) chapters.firstAppFrameSec = sinceStart(); };
  const appOrigin = new URL(E2E.attachmentsAppUrl).origin;

  // Keyed on what is visible, not only on the URL. A trip blanks the page and fails the film on
  // purpose: the frame is already recorded, so a person must review the video. Never log the text.
  // The actor's literal credentials are compared here in Node, never passed into the page: call
  // arguments could land in the failure trace. Short values are dropped (includes('') is always true).
  const filmLiterals = [actor.apiKey, actor.secretKey, actor.tokens.access, actor.tokens.refresh, actor.email, actor.password]
    .filter((v): v is string => typeof v === 'string' && v.length >= 8);
  // What counts is what a viewer can see. Every dashboard page also mounts text no one can see, e.g. the
  // closed gateway side panel (frontend/src/layouts/dashboard/index.jsx mounts NavGatewayPanel always;
  // closed, NavGatewayPanel.jsx keeps its 200 px item column at opacity 0 inside a 0 px overflow:hidden
  // box, and its items include an "API Keys" label). A box-in-viewport test counted that label.
  const readVisibleText = () => page.evaluate(() => {
    // Everything used here is defined here: this function runs in the page, not in Node.
    const band = document.getElementById('__film_caption');
    const bandBox = band && getComputedStyle(band).display !== 'none' ? band.getBoundingClientRect() : null;
    const underBand = (x: number, y: number) => bandBox !== null
      && x >= bandBox.left && x <= bandBox.right && y >= bandBox.top && y <= bandBox.bottom;
    const styles = new Map<Element, CSSStyleDeclaration>();
    const css = (el: Element): CSSStyleDeclaration => {
      let s = styles.get(el);
      if (!s) { s = getComputedStyle(el); styles.set(el, s); }
      return s;
    };
    const alphas = new Map<Element, number>();
    // Effective opacity: the product of the element's and all its ancestors' opacity.
    const alpha = (el: Element | null): number => {
      if (!el) return 1;
      const known = alphas.get(el);
      if (known !== undefined) return known;
      const own = Number(css(el).opacity);
      const value = (Number.isFinite(own) ? own : 1) * alpha(el.parentElement);
      alphas.set(el, value);
      return value;
    };
    const covers = new Map<Element, boolean>();
    // A layer hides what is under it only with a near-solid background colour. A translucent backdrop,
    // a gradient or an unparsed colour format hides nothing, so text behind it still counts.
    const opaque = (el: Element): boolean => {
      const known = covers.get(el);
      if (known !== undefined) return known;
      const m = /^rgba?\(([^)]*)\)$/.exec(css(el).backgroundColor.trim());
      const parts = m ? m[1].split(/[\s,/]+/).filter(Boolean) : [];
      const a = parts.length === 3 ? 1
        : parts.length === 4 ? (parts[3].endsWith('%') ? parseFloat(parts[3]) / 100 : Number(parts[3])) : 0;
      const value = Number.isFinite(a) && a * alpha(el) >= 0.9;
      covers.set(el, value);
      return value;
    };
    type Box = { left: number; top: number; right: number; bottom: number };
    const meet = (a: Box, b: Box): Box => ({ left: Math.max(a.left, b.left), top: Math.max(a.top, b.top),
      right: Math.min(a.right, b.right), bottom: Math.min(a.bottom, b.bottom) });
    const empty = (b: Box) => b.right - b.left < 1 || b.bottom - b.top < 1;
    const same = (a: Box, b: Box) => a.left === b.left && a.top === b.top && a.right === b.right && a.bottom === b.bottom;
    const view: Box = { left: 0, top: 0, right: innerWidth, bottom: innerHeight };
    // Boxes that never clip: overflow does not apply to them (an inline box has no client box).
    const NO_CLIP_DISPLAY = /^(inline|contents|table-(row|column|header|footer)(-group)?)$/;
    const clips = new Map<Element, Box>();
    // The viewport cut down by the padding box of every box that clips this element's text: the element
    // itself and its ancestors, on each axis whose overflow is not visible. An absolutely positioned box
    // escapes static ancestors up to its containing block, a fixed one all of them. Body and root are
    // skipped: their overflow goes to the viewport, which is already the start. Transforms and containment
    // (which also trap positioned boxes) are not modelled, so a clip can come out too loose (then sampling
    // falls back to the old, sparser spread over the whole line) or too tight (the caller also samples the
    // unclipped box, so that costs sample density only).
    const clipOf = (el: Element): Box => {
      const known = clips.get(el);
      if (known) return known;
      let box = view;
      let mode = '';
      for (let a: Element | null = el; a; a = a.parentElement) {
        if (a === document.body || a === document.documentElement) break;
        const s = css(a);
        if (a !== el && mode === 'fixed') break;
        if (a !== el && mode === 'absolute' && s.position === 'static') continue;
        if (!NO_CLIP_DISPLAY.test(s.display) && (s.overflowX !== 'visible' || s.overflowY !== 'visible')) {
          const r = a.getBoundingClientRect();
          const left = r.left + a.clientLeft, top = r.top + a.clientTop;
          const cutX = s.overflowX !== 'visible', cutY = s.overflowY !== 'visible';
          box = meet(box, {
            left: cutX ? left : -Infinity, right: cutX ? left + a.clientWidth : Infinity,
            top: cutY ? top : -Infinity, bottom: cutY ? top + a.clientHeight : Infinity,
          });
        }
        mode = s.position;
      }
      clips.set(el, box);
      return box;
    };
    const SAMPLES: [number, number][] = [[0.5, 0.5], [0.15, 0.5], [0.85, 0.5], [0.5, 0.2], [0.5, 0.8]];
    // Seen when, at some sample point inside one of its boxes and outside the caption band, walking the hit
    // stack down from the top reaches the element (or a descendant) before any opaque layer. Each line box
    // is first cut to the viewport and to the clipping boxes above (clipOf), and empty results are dropped;
    // every remaining box is sampled (no cap on the raw list, so lines further down are never skipped).
    // A line box from getClientRects() is the whole line even where a clip shows only its start, so the
    // clipped box gets a leading-edge point, and the unclipped (viewport-only) box is sampled after it in
    // case the clip model was too tight. The hit stack itself leaves out what clipping hides, so extra
    // points cannot add a false hit. elementsFromPoint skips pointer-events:none layers: for the caption
    // band the band box above stands in, and text that is itself pointer-events:none cannot be hit at all,
    // so it counts wherever a sample point is outside the band.
    const seen = (el: Element, boxes: ArrayLike<DOMRect>) => {
      const style = css(el);
      if (style.visibility !== 'visible' || alpha(el) < 0.05) return false;
      const passThrough = style.pointerEvents === 'none';
      const clip = clipOf(el);
      const clipped: Box[] = [], unclipped: Box[] = [];
      for (const r of Array.from(boxes)) {
        const inView = meet(r, view);
        if (empty(inView)) continue;
        const inClip = meet(inView, clip);
        if (!empty(inClip)) clipped.push(inClip);
        if (empty(inClip) || !same(inClip, inView)) unclipped.push(inView);
      }
      for (const b of [...clipped, ...unclipped]) {
        const w = b.right - b.left, h = b.bottom - b.top;
        const points: [number, number][] = [[b.left + Math.min(4, w / 2), b.top + h / 2]];
        for (const [fx, fy] of SAMPLES) points.push([b.left + w * fx, b.top + h * fy]);
        for (const [x, y] of points) {
          if (underBand(x, y)) continue;
          if (passThrough) return true;
          for (const layer of document.elementsFromPoint(x, y)) {
            if (layer === el || el.contains(layer)) return true;
            if (layer.contains(el)) continue;
            if (opaque(layer)) break;
          }
        }
      }
      return false;
    };
    const out: string[] = [];
    const range = document.createRange();
    const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      const el = n.parentElement, text = n.textContent || '';
      if (!el || !text.trim() || el.closest('#__film_caption')) continue;
      range.selectNodeContents(n);
      if (seen(el, range.getClientRects())) out.push(text);
    }
    for (const el of Array.from(document.querySelectorAll<HTMLInputElement | HTMLTextAreaElement>('input, textarea'))) {
      if (el.closest('#__film_caption') || (!el.value && !el.placeholder) || !seen(el, el.getClientRects())) continue;
      if (el.value) out.push(el.value);
      if (el.placeholder) out.push(el.placeholder);
    }
    return out;
  });
  const guard = async () => {
    const url = new URL(page.url());
    const allowed = url.protocol === 'about:' || (url.origin === appOrigin
      && /^\/dashboard\/observe\/[0-9a-f-]{36}\/(llm-tracing|voice\/[0-9a-f-]{36})\/?$/.test(url.pathname));
    // A read that fails twice (say, a context torn down mid-navigation) trips: an unread frame is not a clean one.
    let visibleText: string[] | null = await readVisibleText().catch(() => null);
    if (visibleText === null) {
      await page.waitForTimeout(500);
      visibleText = await readVisibleText().catch(() => null);
    }
    const rules: string[] = [];
    if (!allowed) rules.push('route');
    if (visibleText === null) rules.push('unreadable');
    else {
      if (visibleText.some(t => FILM_FORBIDDEN.test(t))) rules.push('pattern');
      if (visibleText.some(t => filmLiterals.some(v => t.includes(v)))) rules.push('literal');
    }
    if (rules.length) {
      await page.setContent(filmCardHtml(FILM_TITLE, '', '')).catch(() => {});
      // The rule names only; never the matched text.
      testInfo.annotations.push({ type: 'film-guard-tripped', description: `rule: ${rules.join('+')}` });
      throw new FilmGuardTrip('film guard tripped');
    }
  };

  // ---- presentation ----
  let lastCaption = '';
  const setCaption = async (text: string) => {
    if (text.length > 92) throw new Error(`caption longer than one line (${text.length})`);
    if (FILM_CAPTION_BANNED.test(text)) throw new Error('caption wording');
    lastCaption = text;
    await page.evaluate((t: string) => {
      try { sessionStorage.setItem('__film_caption', t); } catch { /* opaque origin */ }
      const el = document.getElementById('__film_caption');
      if (el) { el.textContent = t; el.style.display = t ? 'flex' : 'none'; }
    }, text);
  };
  const cardFoot = async (line: string) => {
    await page.evaluate((text: string) => {
      const el = document.querySelector<HTMLElement>('.foot');
      if (el) el.innerText = text;
    }, `${FILM_FOOT}\n${line}`).catch(() => {});
  };
  const hold = async (ms = 2500) => { await guard(); await page.waitForTimeout(ms); };
  const glide = async (l: Locator, timeout = UI_READY) => {
    await l.waitFor({ state: 'visible', timeout });
    await l.evaluate(el => el.scrollIntoView({ behavior: 'smooth', block: 'center' }));
    await page.waitForTimeout(500);
    const b = await l.boundingBox();
    if (b) await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2, { steps: 15 });
    await page.waitForTimeout(350);
  };
  // Rests the cursor just left of the text, so it does not cover what the viewer should read.
  const point = async (l: Locator, timeout = UI_READY) => {
    await l.waitFor({ state: 'visible', timeout });
    await l.evaluate(el => el.scrollIntoView({ behavior: 'smooth', block: 'center' }));
    await page.waitForTimeout(500);
    const b = await l.boundingBox();
    if (b) await page.mouse.move(Math.max(4, b.x - 22), b.y + Math.min(b.height / 2, 12), { steps: 15 });
    await page.waitForTimeout(350);
  };
  const clickIt = async (l: Locator, after = 1800, timeout = UI_READY) => { await glide(l, timeout); await l.click(); await hold(after); };
  const closeZoom = async () => {
    const close = page.getByRole('button', { name: 'Close image' }).first();
    if (await close.isVisible().catch(() => false)) await close.click().catch(() => {});
  };
  // The full-size dialog has no accessible name (its aria-label goes to the Modal root, not the
  // role=dialog Paper), so find it by its Close image button. Its img alt is the item label, the same
  // as the inline thumbnail's, so the img lookup stays scoped to the dialog. The dialog mints its own
  // grant and shows a Skeleton first: wait until its image has actually decoded.
  const zoomShown = async (label: string) => {
    const zoomDialog = page.getByRole('dialog')
      .filter({ has: page.getByRole('button', { name: 'Close image', exact: true }) });
    const img = zoomDialog.getByRole('img', { name: label, exact: true });
    await img.waitFor({ state: 'visible', timeout: 20_000 });
    await expect.poll(() => img.evaluate((n: HTMLImageElement) => n.complete && n.naturalWidth > 0),
      { timeout: 20_000 }).toBe(true);
  };

  // ---- scene bookkeeping: only a guard trip (or a core seed failure) may fail the test ----
  let current: { traceId: string; span: string | null } | null = null;
  const scene = async (title: string, body: () => Promise<void>) => {
    await test.step(title, async () => {
      const atSec = sinceStart();
      try {
        await body();
        results.push({ scene: title, ok: true, atSec });
      } catch (e) {
        if (e instanceof FilmGuardTrip) throw e;
        // Cut to a neutral card at once: whatever the failure left on screen (a half-loaded drawer, an
        // error toast, a browser error page naming the origin) must not stay on camera while the next
        // scene waits on the backend. setContent does not navigate, so the stored caption is still
        // cleared on the app origin below.
        await page.setContent(filmCardHtml(FILM_TITLE, '', '')).catch(() => {});
        current = null;
        const error = filmErrorLine(e);
        results.push({ scene: title, ok: false, atSec, error });
        testInfo.annotations.push({ type: 'film-scene-failed', description: `${title}: ${error}` });
        await setCaption('').catch(() => {});
      }
    });
  };
  /** One optional moment inside a scene; a miss skips only this moment. */
  const beat = async (what: string, body: () => Promise<void>): Promise<boolean> => {
    try {
      await body();
      return true;
    } catch (e) {
      if (e instanceof FilmGuardTrip) throw e;
      testInfo.annotations.push({ type: 'film-beat-skipped', description: `${what}: ${filmErrorLine(e)}` });
      await closeZoom();
      // The scene goes on filming, so check what the miss left on screen: a forbidden text or an
      // off-route page (including a browser error page) fails the film instead of being filmed silently.
      await guard();
      return false;
    }
  };
  const prep = async (what: string, body: () => Promise<void>) => {
    const atSec = sinceStart();
    try {
      await body();
      results.push({ scene: `prep: ${what}`, ok: true, atSec });
    } catch (e) {
      if (e instanceof FilmGuardTrip) throw e;
      const error = filmErrorLine(e);
      results.push({ scene: `prep: ${what}`, ok: false, atSec, error });
      testInfo.annotations.push({ type: 'film-prep-failed', description: `${what}: ${error}` });
    }
  };

  // ---- data reads ----
  const occurrenceRows = (projectId: string, ids: readonly string[]): Promise<AttachmentRow[]> =>
    readAttachmentOccurrences(probe, { organizationId: actor.organizationId, workspaceId: actor.workspaceId, projectId }, ids);
  const countIn = async (projectId: string, ids: readonly string[], state: string) =>
    (await occurrenceRows(projectId, ids)).filter(r => r.bound && !r.deleted && r.state === state).length;
  const gate = async (projectId: string, ids: readonly string[], state: string, timeout: number) => {
    if (!ids.length) throw new Error('not seeded');
    await expect.poll(() => countIn(projectId, ids, state), { timeout, intervals: [2000, 5000] }).toBe(ids.length);
  };
  const voiceRecording = async (projectId: string, traceId: string) => {
    const detail = await actor.api.get<VoiceDetail>(VOICE_DETAIL, { trace_id: traceId, project_id: projectId }).catch(() => null);
    return detail?.result?.recording_attachment ?? null;
  };

  // ---- UI navigation (only the traces tab and the Voice page are ever opened) ----
  const tracesTab = (projectId: string) => `${E2E.attachmentsAppUrl}/dashboard/observe/${projectId}/llm-tracing?tab=traces`;
  const drawerFor = (traceId: string) =>
    page.locator('.MuiDrawer-paper:visible').filter({ has: page.getByText(traceId, { exact: true }) });
  const openTrace = async (projectId: string, traceId: string) => {
    current = null;
    markFirstFrame();
    await page.goto(tracesTab(projectId));
    if (lastCaption) await setCaption(lastCaption);
    const row = page.locator(`.clean-data-table:visible .ag-row[row-id="${traceId}"] [col-id="trace_name"]`);
    await row.waitFor({ state: 'visible', timeout: UI_READY });
    await hold(2000);
    await clickIt(row, 1500);
    const drawer = drawerFor(traceId);
    await drawer.waitFor({ state: 'visible', timeout: UI_READY });
    // The drawer selects the root itself; clicking a selected span would deselect it.
    current = { traceId, span: null };
    return drawer;
  };
  const selectSpan = async (drawer: Locator, name: string) => {
    await clickIt(drawer.getByText(name, { exact: true }).first(), 2000);
    if (current) current.span = name;
  };
  const ensureSpan = async (projectId: string, traceId: string, span: string | null) => {
    const drawer = current !== null && current.traceId === traceId ? drawerFor(traceId) : await openTrace(projectId, traceId);
    if (span !== null && (current === null || current.span !== span)) await selectSpan(drawer, span);
    return drawer;
  };
  const openConversation = async (drawer: Locator, timeout = UI_READY) => {
    await clickIt(drawer.getByRole('button', { name: 'Conversation', exact: true }), 1000, timeout);
    const panel = drawer.getByRole('region', { name: 'Conversation', exact: true });
    await panel.waitFor({ state: 'visible', timeout: 30_000 });
    return panel;
  };

  const api = await newBackendRequest({ baseURL: E2E.apiUrl });
  const otlpCfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey };
  const sendSpans = (projectName: string, scope: string, spans: OtlpSpan[]) => sendOtlpExport(api, otlpCfg,
    { resourceSpans: [{ resource: filmResource(projectName), scopeSpans: [{ scope: { name: scope }, spans }] }] });
  try {
    // S00. The video starts with the page, so the minutes of seeding below show this card.
    await scene('Title card while sample data is prepared', async () => {
      await page.setContent(filmCardHtml(FILM_TITLE, FILM_SUBTITLE, FILM_FOOT));
      await hold(1500);
    });
    await cardFoot('Preparing sample calls…');

    // ---- core tier: any upload still failing after its throttle retries fails the film by design ----
    const core = await test.step('film seed: sample calls and a model trace', async () => {
      // Not upload(): it cannot retry a refused item without re-uploading the items before it.
      const seedAll = async (projectName: string, projectId: string, traceHex: string, items: FilmItem[]) => {
        const r = await tryUpload(api, actor, projectName, projectId, traceHex, items, throttle);
        if (r.failed.length || r.seeded.length !== items.length) throw new Error(`core seed: ${r.failed.join('; ')}`);
        return r;
      };
      const tag = `${testInfo.workerIndex}${Date.now().toString(36).slice(-4)}`;
      const voiceName = `Acme voice support ${tag}`, shopName = `Acme shopping assistant ${tag}`;
      const voiceProject = await createProject(actor, voiceName);
      const shopProject = await createProject(actor, shopName);
      const lkHex = hex(16), pcHex = hex(16), shopHex = hex(16);
      const lkRoot = hex(8), lkSession = hex(8), lkLookup = hex(8), pcRoot = hex(8), pcInventory = hex(8);
      const shopRoot = hex(8), describeSpan = hex(8), composeSpan = hex(8);
      // Both calls use the 7 s recording so playback is visible; content hashes are not unique keys.
      const lk = await seedAll(voiceName, voiceProject, lkHex, [
        { name: 'support-call', ...filmRecording(LIVEKIT_OGG), parentSpanId: lkSession }]);
      const pc = await seedAll(voiceName, voiceProject, pcHex, [
        { name: 'store-call', ...filmRecording(LIVEKIT_OGG), parentSpanId: pcRoot }]);
      const shop = await seedAll(shopName, shopProject, shopHex, [
        { name: 'product-photo', bytes: canvasPng(640, 400, productPhoto), mime: 'image/png', modality: 'image',
          direction: 'input', purpose: 'model_input', placement: { message_index: 1, part_index: 1, role: 'user' },
          parentSpanId: describeSpan },
        { name: 'turn-audio', bytes: toneWav(3, [523, 659, 784, 1047]), mime: 'audio/wav', modality: 'audio',
          direction: 'input', purpose: 'turn_recording', parentSpanId: describeSpan },
        { name: 'size-chart', bytes: pdf(`size-chart-${tag}`), mime: 'application/pdf', modality: 'document',
          direction: 'input', purpose: 'document', placement: { message_index: 1, part_index: 2, role: 'user' },
          parentSpanId: describeSpan },
      ]);
      const [photo, turnAudio, sizeChart] = shop.seeded;

      const callStart = Date.now() - 10_000, shopStart = Date.now() - 6_000;
      const lkSessionName = `support-call-${tag}`, pcSessionName = `store-call-${tag}`;
      await sendSpans(voiceName, 'livekit-agents', [
        spanAt(lkHex, lkRoot, LIVEKIT_ROOT, callStart, 0, DURATION_MS.livekit, [str(LIVEKIT_JOB_ID, `job-${tag}`),
          str('session.id', lkSessionName), str('fi.conversation.transcript', JSON.stringify(TURNS.map(({ start, end, ...turn }) => ({
            ...turn, start_time_seconds: start / 1000, end_time_seconds: end / 1000,
            timestamp: new Date(callStart + start).toISOString() }))))]),
        spanAt(lkHex, lkSession, LIVEKIT_SESSION, callStart, 0, DURATION_MS.livekit,
          [str('session.id', lkSessionName), ...filmCarriers(lk.session, lk.seeded)], lkRoot),
        spanAt(lkHex, lkLookup, LOOKUP.span, callStart, LOOKUP.start, LOOKUP.end, [str('fi.span.kind', 'TOOL'),
          str('gen_ai.tool.name', LOOKUP.name), str('lk.function_tool.name', LOOKUP.name), str('lk.function_tool.id', `call_${tag}`),
          str('session.id', lkSessionName), str('input.value', JSON.stringify({ order_id: 'A-1042' })),
          str('output.value', JSON.stringify({ status: 'shipped', carrier: 'UPS' }))], lkSession),
      ]);
      await sendSpans(voiceName, 'pipecat', [
        spanAt(pcHex, pcRoot, PIPECAT_ROOT, callStart, 0, DURATION_MS.livekit, [str('fi.span.kind', PIPECAT_KIND),
          str('gen_ai.span.kind', PIPECAT_KIND), str('session.id', pcSessionName), ...filmCarriers(pc.session, pc.seeded)]),
        spanAt(pcHex, pcInventory, INVENTORY.name, callStart, INVENTORY.start, INVENTORY.end, [str('fi.span.kind', 'tool'),
          str('session.id', pcSessionName), str('input.value', JSON.stringify({ sku: 'JKT-NAVY-M' })),
          str('output.value', JSON.stringify({ in_stock: true, quantity: 12 }))], pcRoot),
      ]);
      const messages = JSON.stringify([
        { role: 'system', content: FILM_SYSTEM },
        { role: 'user', content: [{ type: 'text', text: FILM_USER_TEXT },
          { type: 'image_url', image_url: { url: `fi-attachment:${photo.occurrenceId}` } },
          { type: 'file', file: { file_id: `fi-attachment:${sizeChart.occurrenceId}` } }] },
      ]);
      await sendSpans(shopName, 'shopping-assistant', [
        spanAt(shopHex, shopRoot, 'shopping-assistant', shopStart, 0, 3000, [str('fi.span.kind', 'agent'),
          str('input.value', FILM_USER_TEXT), str('output.value', FILM_REPLY)]),
        spanAt(shopHex, describeSpan, 'describe_product', shopStart, 200, 1600, [str('fi.span.kind', 'llm'),
          str('input.value', messages), str('input.mime_type', 'application/json'), str('output.value', FILM_DESCRIPTION),
          str('turn.audio', `fi-attachment:${turnAudio.occurrenceId}`), ...filmCarriers(shop.session, shop.seeded)], shopRoot),
        spanAt(shopHex, composeSpan, 'compose_reply', shopStart, 1700, 2800, [str('fi.span.kind', 'llm'),
          str('input.value', 'Write a short reply for the customer.'), str('output.value', FILM_REPLY)], shopRoot),
      ]);
      return { tag, voiceName, shopName, voiceProject, shopProject, shopHex, describeSpan, composeSpan, lkLookup,
        lkTraceId: dashed(lkHex), pcTraceId: dashed(pcHex), shopTraceId: dashed(shopHex),
        lkRec: lk.seeded[0], pcRec: pc.seeded[0], shopSeeded: shop.seeded };
    });
    await cardFoot('Processing the sample media…');
    await test.step('film seed: core media ready', async () => {
      await expect(async () => {
        const rows = [
          ...await occurrenceRows(core.voiceProject, [core.lkRec.occurrenceId, core.pcRec.occurrenceId]),
          ...await occurrenceRows(core.shopProject, core.shopSeeded.map(s => s.occurrenceId)),
        ];
        // A count only: the rows carry storage locators that must not reach an error message.
        expect(rows.filter(r => r.bound && !r.deleted && r.state === 'ready').length).toBe(5);
      }).toPass({ timeout: 120_000, intervals: [2000, 5000] });
    });

    // ---- optional tier: after the core is ready, so the shared validation queue serves it first ----
    await cardFoot('Adding screenshots, clips and documents…');
    const opt: FilmOptional = { outImage: null, outAudio: null, outVideo: null, fallback: null, screensHex: null, screens: [],
      statesHex: null, pendingImage: null, pendingClip: null, segment: null, callCHex: null, callCItem: null, callDHex: null,
      callDItems: [], voicemailHex: null, voicemail: null };
    const pick = (r: FilmUpload, name: string) => r.seeded.find(s => s.name === name) ?? null;
    const noFailures = (r: FilmUpload) => { if (r.failed.length) throw new Error(r.failed.join('; ')); };
    await prep('output image, audio and video on compose_reply', async () => {
      let webm: Buffer | null = null;
      try {
        webm = readFileSync(new URL('../../../futureagi/tracer/tests/fixtures/attachments/clip.webm', import.meta.url));
      } catch { webm = null; }
      const items: FilmItem[] = [
        { name: 'output-image', bytes: canvasPng(800, 500, outputImage), mime: 'image/png', modality: 'image',
          direction: 'output', purpose: 'model_output', parentSpanId: core.composeSpan },
        { name: 'output-audio', bytes: toneWav(5, [392, 494, 587, 784, 659]), mime: 'audio/wav', modality: 'audio',
          direction: 'output', purpose: 'model_output', parentSpanId: core.composeSpan },
      ];
      if (webm) items.push({ name: 'output-video', bytes: webm, mime: 'video/webm', modality: 'video',
        direction: 'output', purpose: 'model_output', parentSpanId: core.composeSpan });
      // The spans exist already: binding uses the upload's own parent, so no new OTLP is needed.
      const r = await tryUpload(api, actor, core.shopName, core.shopProject, core.shopHex, items, throttle);
      opt.outImage = pick(r, 'output-image'); opt.outAudio = pick(r, 'output-audio'); opt.outVideo = pick(r, 'output-video');
      noFailures(r);
      if (!webm) throw new Error('clip.webm unreadable');
    });
    await prep('unreferenced turn audio on describe_product', async () => {
      // In no attribute and no carrier, so it lands on the fallback "Turn audio" row.
      const r = await tryUpload(api, actor, core.shopName, core.shopProject, core.shopHex, [
        { name: 'turn-audio-2', bytes: toneWav(2, [440, 554, 659, 880]), mime: 'audio/wav', modality: 'audio',
          direction: 'input', purpose: 'turn_recording', parentSpanId: core.describeSpan }], throttle);
      opt.fallback = pick(r, 'turn-audio-2');
      noFailures(r);
    });
    await prep('computer-use screenshots trace', async () => {
      const traceHex = hex(16), root = hex(8), tools = [hex(8), hex(8), hex(8)];
      const names = ['open_store_page', 'search_product', 'add_to_cart'];
      const inputs = [{ page: 'jackets' }, { query: 'navy jacket' }, { sku: 'JKT-NAVY-M', quantity: 1 }];
      const r = await tryUpload(api, actor, core.shopName, core.shopProject, traceHex, tools.map((spanId, i): FilmItem => ({
        name: `screen-${i + 1}`, bytes: canvasPng(960, 600, mockScreen(i)), mime: 'image/png', modality: 'image',
        direction: 'output', purpose: 'computer_screenshot', parentSpanId: spanId })), throttle);
      const base = Date.now() - 6_000;
      await sendSpans(core.shopName, 'browser-agent', [
        spanAt(traceHex, root, 'browser-agent', base, 0, 4000, [str('fi.span.kind', 'agent'),
          str('input.value', 'Add a navy jacket in size M to the cart.')]),
        ...tools.map((spanId, i) => spanAt(traceHex, spanId, names[i], base, 400 + i * 1200, 1200 + i * 1200,
          [str('fi.span.kind', 'tool'), str('input.value', JSON.stringify(inputs[i]))], root)),
      ]);
      opt.screensHex = traceHex; opt.screens = r.seeded;
      noFailures(r);
    });
    await prep('upload states trace', async () => {
      const traceHex = hex(16), root = hex(8), child = hex(8);
      const r = await tryUpload(api, actor, core.shopName, core.shopProject, traceHex, [
        { name: 'pending-image', bytes: png([90, 120, 200]), mime: 'image/png', modality: 'image', direction: 'output',
          purpose: 'model_output', parentSpanId: child, initOnly: true },
        { name: 'pending-clip', bytes: toneWav(1, [440]), mime: 'audio/wav', modality: 'audio', direction: 'input',
          purpose: 'turn_recording', parentSpanId: child, initOnly: true },
        { name: 'segment', bytes: toneWav(2, [330, 392, 494]), mime: 'audio/wav', modality: 'audio', direction: 'output',
          purpose: 'tool_result', parentSpanId: child, recording: { recording_id: randomUUID(), segment_index: 0 } },
      ], throttle);
      const pendingClip = pick(r, 'pending-clip');
      const base = Date.now() - 5_000;
      await sendSpans(core.shopName, 'media-capture', [
        spanAt(traceHex, root, 'media-capture-agent', base, 0, 2500, [str('fi.span.kind', 'agent')]),
        spanAt(traceHex, child, 'capture_states', base, 300, 2200, [str('fi.span.kind', 'llm'),
          str('input.value', 'Describe the screen and the caller audio.'), str('output.value', 'Still collecting media.'),
          ...(pendingClip ? [str('turn.audio', `fi-attachment:${pendingClip.occurrenceId}`)] : [])], root),
      ]);
      opt.statesHex = traceHex; opt.pendingImage = pick(r, 'pending-image'); opt.pendingClip = pendingClip;
      opt.segment = pick(r, 'segment');
      noFailures(r);
    });
    await prep('call recording states', async () => {
      const cHex = hex(16), cRoot = hex(8), dHex = hex(16), dRoot = hex(8);
      const c = await tryUpload(api, actor, core.voiceName, core.voiceProject, cHex, [
        { name: 'call-c', ...filmRecording(RECORDING_OGG), parentSpanId: cRoot, initOnly: true }], throttle);
      const d = await tryUpload(api, actor, core.voiceName, core.voiceProject, dHex, [
        { name: 'call-d-1', ...filmRecording(RECORDING_OGG), parentSpanId: dRoot },
        { name: 'call-d-2', ...filmRecording(LIVEKIT_OGG), parentSpanId: dRoot }], throttle);
      const base = Date.now() - 9_000;
      await sendSpans(core.voiceName, 'pipecat', [
        spanAt(cHex, cRoot, PIPECAT_ROOT, base, 0, 7000, [str('fi.span.kind', PIPECAT_KIND), str('gen_ai.span.kind', PIPECAT_KIND),
          str('session.id', `returns-call-${core.tag}`)]),
        spanAt(dHex, dRoot, PIPECAT_ROOT, base, 0, 7000, [str('fi.span.kind', PIPECAT_KIND), str('gen_ai.span.kind', PIPECAT_KIND),
          str('session.id', `billing-call-${core.tag}`)]),
      ]);
      opt.callCItem = pick(c, 'call-c'); opt.callCHex = opt.callCItem ? cHex : null;
      opt.callDItems = d.seeded; opt.callDHex = d.seeded.length === 2 ? dHex : null;
      noFailures(c); noFailures(d);
    });
    await prep('voicemail trace', async () => {
      const traceHex = hex(16), root = hex(8), child = hex(8), sessionName = `voicemail-${core.tag}`;
      const r = await tryUpload(api, actor, core.shopName, core.shopProject, traceHex, [
        { name: 'voicemail', bytes: toneWav(3, [349, 440, 523, 440]), mime: 'audio/wav', modality: 'audio',
          direction: 'output', purpose: 'tool_result', parentSpanId: child }], throttle);
      const base = Date.now() - 5_000;
      await sendSpans(core.shopName, 'voicemail', [
        spanAt(traceHex, root, 'voicemail-agent', base, 0, 2000, [str('fi.span.kind', 'agent'), str('session.id', sessionName)]),
        spanAt(traceHex, child, 'fetch_voicemail', base, 200, 1400, [str('fi.span.kind', 'tool'), str('session.id', sessionName),
          str('input.value', JSON.stringify({ mailbox: 'support' })), str('output.value', JSON.stringify({ messages: 1 }))], root),
      ]);
      opt.voicemailHex = traceHex; opt.voicemail = pick(r, 'voicemail');
      noFailures(r);
    });

    // ---- readiness before any app frame (each wait is non-fatal) ----
    await cardFoot('Processing the call recordings…');
    await prep('voice projections ready', async () => {
      for (const traceId of [core.lkTraceId, core.pcTraceId]) {
        await expect.poll(async () => {
          const rec = await voiceRecording(core.voiceProject, traceId);
          return rec ? [rec.state, rec.manifest?.duration_ms ?? null] : null;
        }, { timeout: UI_READY, intervals: [2000, 5000] }).toStrictEqual(['ready', DURATION_MS.livekit]);
      }
    });
    // Peaks are fetched once when the player mounts, so they must be ready before the call opens.
    await prep('LiveKit waveform peaks ready', async () => {
      await expect.poll(() => probe.pg<{ state: string }>(`SELECT d.state FROM tracer_attachmentrecordingderivative d JOIN tracer_attachment a ON a.id=d.attachment_id WHERE a.client_id=$1 AND d.representation='peaks'`,
        [core.lkRec.attachmentId]), POLL.ASYNC_JOB).toEqual([{ state: 'ready' }]);
    });
    await prep('optional media ready', async () => {
      const ids = (items: (FilmSeeded | null)[]) => items.filter(present).map(s => s.occurrenceId);
      const wanted: { projectId: string; ids: string[]; state: string }[] = [
        { projectId: core.shopProject, state: 'ready',
          ids: ids([opt.outImage, opt.outAudio, opt.outVideo, opt.fallback, ...opt.screens, opt.segment, opt.voicemail]) },
        { projectId: core.shopProject, state: 'pending_upload', ids: ids([opt.pendingImage, opt.pendingClip]) },
        { projectId: core.voiceProject, state: 'ready', ids: ids(opt.callDItems) },
        { projectId: core.voiceProject, state: 'pending_upload', ids: ids([opt.callCItem]) },
      ].filter(w => w.ids.length > 0);
      if (!wanted.length) throw new Error('nothing optional seeded');
      await expect.poll(async () => {
        let met = 0;
        for (const w of wanted) if (await countIn(w.projectId, w.ids, w.state) === w.ids.length) met += 1;
        return met;
      }, { timeout: 90_000, intervals: [2000, 5000] }).toBe(wanted.length);
    });

    // S01
    await scene('LiveKit call: Conversation tab, seek by turn, tool span, play to end', async () => {
      await setCaption('A voice call opens on its Conversation tab: the recording above, the transcript below');
      const drawer = await openTrace(core.voiceProject, core.lkTraceId);
      await selectSpan(drawer, LIVEKIT_SESSION);
      const panel = await openConversation(drawer);
      const play = panel.getByRole('button', { name: 'Play recording', exact: true });
      const slider = panel.getByRole('slider', { name: 'Recording position' });
      const player = panel.locator('audio');
      await play.waitFor({ state: 'visible', timeout: UI_READY });
      const waveform = panel.getByTestId('recording-waveform');
      const hasWaveform = await expect(waveform).toBeVisible({ timeout: 15_000 }).then(() => true, () => false);
      if (!hasWaveform) testInfo.annotations.push({ type: 'film-beat-skipped', description: 'LiveKit waveform not shown' });
      await hold(3000);
      if (hasWaveform) await beat('point at the waveform', async () => { await point(waveform, 5_000); await hold(1500); });
      await setCaption('Clicking a turn moves the recording to that moment');
      await clickIt(panel.getByText(TURNS[2].content, { exact: true }), 2500);
      await clickIt(panel.getByText(TURNS[1].content, { exact: true }), 2500);
      await setCaption('A tool call opens its span on the right; the recording stays where it was');
      const tool = panel.getByRole('button', { exact: true,
        name: `View span ${LOOKUP.name}, tool call, from 0:03.0 to 0:04.0 after call start` });
      await glide(tool);
      await tool.click();
      if (current) current.span = LOOKUP.span;
      await expect(drawer.getByText(core.lkLookup, { exact: true })).toBeVisible({ timeout: 15_000 });
      await hold(3000);
      await setCaption('Play runs the call to its end; the position and waveform follow along');
      await slider.focus();
      await slider.press('Home');
      await clickIt(play, 2500);
      await clickIt(panel.getByRole('button', { name: 'Pause recording', exact: true }), 2000);
      await clickIt(play, 300);
      await expect.poll(() => player.evaluate(endedAfter, 6500), { timeout: 20_000 }).toStrictEqual([true, true]);
      await hold(2000);
    });

    // S02
    await scene('Pipecat call without a transcript: background activity and playback', async () => {
      await setCaption('A call without a transcript still lists its tool calls, timed from the start of the call');
      const drawer = await openTrace(core.voiceProject, core.pcTraceId);
      const panel = await openConversation(drawer);
      const play = panel.getByRole('button', { name: 'Play recording', exact: true });
      const slider = panel.getByRole('slider', { name: 'Recording position' });
      const player = panel.locator('audio');
      await play.waitFor({ state: 'visible', timeout: UI_READY });
      await hold(3000);
      await beat('point at background activity', async () => {
        await point(panel.getByRole('region', { name: 'Background activity', exact: true }), 10_000);
        await hold(1500);
      });
      await setCaption('Its tool call opens on the right; the recording still plays to the end');
      await clickIt(panel.getByTestId('call-activity-row').first(), 3000);
      if (current) current.span = INVENTORY.name;
      await slider.focus();
      await slider.press('Home');
      await clickIt(play, 300);
      await expect.poll(() => player.evaluate(endedAfter, 6500), { timeout: 20_000 }).toStrictEqual([true, true]);
      await hold(2000);
    });

    // S03
    await scene('Voice page player for the same call', async () => {
      current = null;
      markFirstFrame();
      await page.goto(`${E2E.attachmentsAppUrl}/dashboard/observe/${core.voiceProject}/voice/${core.lkTraceId}`);
      const recording = page.getByLabel('Attachment recording', { exact: true });
      await recording.waitFor({ state: 'visible', timeout: UI_READY });
      await setCaption("The same recording plays on the call's Voice page");
      await hold(1500);
      await beat('recording title', async () => {
        await point(recording.getByText('Mixed recording', { exact: true }).first(), 10_000);
        await hold(3000);
      });
      await beat('turn seek on the Voice page', async () => {
        await clickIt(page.getByText(TURNS[2].content, { exact: true }).first(), 2000, 10_000);
      });
      const slider = recording.getByRole('slider', { name: 'Recording position' });
      await slider.focus();
      await slider.press('Home');
      // Media is fetched only on Play.
      await clickIt(recording.getByRole('button', { name: 'Play recording', exact: true }), 300);
      await expect.poll(() => recording.locator('audio').evaluate(endedAfter, 6500), { timeout: 30_000 })
        .toStrictEqual([true, true]);
      await hold(2000);
    });

    // S04
    await scene('Model span: image inside the user message, full-size view', async () => {
      await setCaption('Images appear inside the message where the model received them');
      const drawer = await ensureSpan(core.shopProject, core.shopTraceId, 'describe_product');
      await beat('switch to the Chat view', async () => {
        await clickIt(drawer.getByRole('tab', { name: 'Chat', exact: true }), 1200, 10_000);
      });
      const message = drawer.locator('div').filter({ hasText: FILM_USER_TEXT })
        .filter({ has: page.getByLabel('Message images') }).last();
      await message.waitFor({ state: 'visible', timeout: UI_READY });
      // Thumbnails load lazily on a short grant: bring the message on screen at once.
      await message.evaluate(el => el.scrollIntoView({ block: 'center' }));
      const image = message.getByLabel('Message images').getByRole('img').first();
      await image.waitFor({ state: 'attached', timeout: UI_READY });
      await expect.poll(() => image.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0),
        { timeout: 30_000 }).toBe(true);
      await point(image);
      await hold(3000);
      await setCaption('Click an image to see it at full size');
      await clickIt(drawer.getByRole('button', { name: 'Open Input · message 2 · part 2 image at full size' }), 500);
      await zoomShown('Input · message 2 · part 2 image');
      await hold(3500);
      await clickIt(page.getByRole('button', { name: 'Close image' }).first(), 1500);
    });

    // S05
    await scene('Clip buttons in Attributes: attribute clip and Turn audio row', async () => {
      await closeZoom();
      await setCaption('Audio named by an attribute plays right in the Attributes table');
      const drawer = await ensureSpan(core.shopProject, core.shopTraceId, 'describe_product');
      await clickIt(drawer.getByRole('button', { name: 'Play clip: turn.audio', exact: true }), 300);
      await beat('clip shows Pause while it plays', async () => {
        await expect(drawer.getByRole('button', { name: 'Pause clip: turn.audio', exact: true })).toBeVisible({ timeout: 10_000 });
      });
      await hold(3500);
      await beat('fallback Turn audio row', async () => {
        const fallback = opt.fallback;
        if (!fallback) throw new Error('not seeded');
        await gate(core.shopProject, [fallback.occurrenceId], 'ready', 15_000);
        await setCaption('Turn audio that no attribute names is listed at the top of the table');
        await clickIt(drawer.getByRole('button', { name: 'Play clip: Turn audio 1', exact: true }), 2500, 15_000);
      });
    });

    // S06
    await scene('Document card with Download', async () => {
      await closeZoom();
      await setCaption('Documents are listed with a download button; they never open inline');
      const drawer = await ensureSpan(core.shopProject, core.shopTraceId, 'describe_product');
      const listed = drawer.getByLabel('Span attachments').first();
      await point(listed.getByText('PDF document', { exact: true }).first());
      await hold(2500);
      const download = listed.getByRole('button', { name: 'Download Input · message 2 · part 3 PDF' });
      await glide(download);
      // Both armed together, so a failed click never leaves an unawaited download wait behind.
      const [saved] = await Promise.all([page.waitForEvent('download', { timeout: 30_000 }), download.click()]);
      const fileName = saved.suggestedFilename();
      await setCaption(/^[\w.-]{1,40}$/.test(fileName) && !FILM_CAPTION_BANNED.test(fileName)
        ? `Saved as ${fileName}; nothing opens in the page` : 'The browser saves the file; nothing opens in the page');
      await hold(2000);
    });

    // S07
    await scene('Attachments list: output image, Load audio, Load video', async () => {
      await closeZoom();
      if (!opt.outImage && !opt.outAudio && !opt.outVideo) throw new Error('not seeded');
      await setCaption('Other media on a span are listed under Attachments and load only when asked');
      const drawer = await ensureSpan(core.shopProject, core.shopTraceId, 'compose_reply');
      const listed = drawer.getByLabel('Span attachments').first();
      await listed.waitFor({ state: 'visible', timeout: 15_000 });
      await listed.evaluate(el => el.scrollIntoView({ block: 'center' }));
      await point(listed.getByText('Attachments', { exact: true }).first(), 10_000);
      await hold(2500);
      let shown = 0;
      shown += Number(await beat('output image full size', async () => {
        const item = opt.outImage;
        if (!item) throw new Error('not seeded');
        await gate(core.shopProject, [item.occurrenceId], 'ready', 15_000);
        await clickIt(drawer.getByRole('button', { name: 'Open Output image at full size' }), 500, 15_000);
        await zoomShown('Output image');
        await hold(3000);
        await clickIt(page.getByRole('button', { name: 'Close image' }).first(), 1200);
      }));
      shown += Number(await beat('Load audio', async () => {
        const item = opt.outAudio;
        if (!item) throw new Error('not seeded');
        await gate(core.shopProject, [item.occurrenceId], 'ready', 15_000);
        await clickIt(drawer.getByRole('button', { name: 'Load audio: Output audio' }), 800, 15_000);
        const audio = drawer.getByLabel('Output audio').and(drawer.locator('audio'));
        await audio.waitFor({ state: 'visible', timeout: 20_000 });
        await expect.poll(() => audio.evaluate((n: HTMLAudioElement) => n.readyState >= 1), { timeout: 20_000 }).toBe(true);
        await glide(audio);
        const box = await audio.boundingBox();
        if (box) await page.mouse.click(box.x + 20, box.y + box.height / 2);
        await page.waitForTimeout(800);
        if (await audio.evaluate((n: HTMLAudioElement) => n.paused))
          await audio.evaluate((n: HTMLAudioElement) => { n.play().catch(() => undefined); });
        await hold(5000);
        await audio.evaluate((n: HTMLAudioElement) => n.pause()).catch(() => {});
      }));
      shown += Number(await beat('Load video', async () => {
        const item = opt.outVideo;
        if (!item) throw new Error('not seeded');
        await gate(core.shopProject, [item.occurrenceId], 'ready', 15_000);
        await clickIt(drawer.getByRole('button', { name: 'Load video: Output video' }), 800, 15_000);
        const video = drawer.getByLabel('Output video').and(drawer.locator('video'));
        await video.waitFor({ state: 'visible', timeout: 20_000 });
        await expect.poll(() => video.evaluate((n: HTMLVideoElement) => n.readyState >= 1), { timeout: 20_000 }).toBe(true);
        await glide(video);
        const box = await video.boundingBox();
        if (box) await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
        await page.waitForTimeout(800);
        if (await video.evaluate((n: HTMLVideoElement) => n.paused))
          await video.evaluate((n: HTMLVideoElement) => { n.play().catch(() => undefined); });
        const seconds = await video.evaluate((n: HTMLVideoElement) => (Number.isFinite(n.duration) ? n.duration : 5));
        await expect.poll(() => video.evaluate((n: HTMLVideoElement) => n.ended),
          { timeout: Math.min(30_000, Math.ceil(seconds * 1000) + 10_000) }).toBe(true);
        await hold(2000);
      }));
      if (!shown) throw new Error('no output media shown');
    });

    // S08
    await scene('Computer-use screenshot filmstrip', async () => {
      await closeZoom();
      const screensHex = opt.screensHex;
      if (!screensHex || opt.screens.length !== 3) throw new Error('not seeded');
      await gate(core.shopProject, opt.screens.map(s => s.occurrenceId), 'ready', 30_000);
      await setCaption('Computer-use screenshots form a step-by-step filmstrip across the trace');
      // The root is selected on open and shows the whole trace's filmstrip; never click it.
      const drawer = await openTrace(core.shopProject, dashed(screensHex));
      const strip = drawer.getByRole('region', { name: 'Computer-use screenshots' });
      await strip.waitFor({ state: 'visible', timeout: 20_000 });
      await strip.evaluate(el => el.scrollIntoView({ block: 'center' }));
      await strip.getByRole('button', { name: 'Zoom Screenshot 1 of 3' }).waitFor({ state: 'visible', timeout: 20_000 });
      await point(strip.getByText('Step 1 of 3', { exact: true }));
      await hold(3000);
      await setCaption('Step through with the arrows, the step numbers or the keyboard');
      await clickIt(strip.getByRole('button', { name: 'Next screenshot' }), 2500);
      await clickIt(strip.getByRole('button', { name: 'Step 3: add_to_cart' }), 2500);
      await strip.press('ArrowLeft');
      await hold(2000);
      // A beat, so a missed full-size view still leaves the View span moment below on film.
      await beat('screenshot full size', async () => {
        const zoom = strip.getByRole('button', { name: 'Zoom Screenshot 2 of 3' });
        await zoom.waitFor({ state: 'visible', timeout: 15_000 });
        await clickIt(zoom, 500);
        await zoomShown('Screenshot 2 of 3');
        await hold(3000);
        await clickIt(page.getByRole('button', { name: 'Close image' }).first(), 1500);
      });
      await setCaption('View span jumps to the step that took the screenshot');
      await clickIt(strip.getByRole('button', { name: 'View span', exact: true }), 3000);
      if (current) current.span = 'search_product';
    });

    // S09
    await scene('Span-level states: uploading, processing clip, incomplete capture', async () => {
      await closeZoom();
      const statesHex = opt.statesHex;
      if (!statesHex) throw new Error('not seeded');
      const pendingImage = opt.pendingImage, pendingClip = opt.pendingClip, segment = opt.segment;
      const pending = [pendingImage, pendingClip].filter(present).map(s => s.occurrenceId);
      const pendingOk = pending.length > 0
        && await gate(core.shopProject, pending, 'pending_upload', 20_000).then(() => true, () => false);
      const segmentOk = segment !== null
        && await gate(core.shopProject, [segment.occurrenceId], 'ready', 20_000).then(() => true, () => false);
      if (!pendingOk && !segmentOk) throw new Error('no upload state reached');
      await setCaption('Media still uploading or only partly captured is labelled instead of shown');
      const drawer = await ensureSpan(core.shopProject, dashed(statesHex), 'capture_states');
      let shown = 0;
      if (pendingOk && pendingImage) shown += Number(await beat('Uploading placeholder', async () => {
        await point(drawer.getByRole('status').filter({ hasText: 'Uploading' }).first(), 15_000);
        await hold(3000);
      }));
      if (pendingOk && pendingClip) shown += Number(await beat('Clip processing in Attributes', async () => {
        await point(drawer.getByRole('status').filter({ hasText: 'Clip processing' }).first(), 15_000);
        await hold(3000);
      }));
      if (segmentOk) shown += Number(await beat('Incomplete capture', async () => {
        await point(drawer.getByRole('status').filter({ hasText: 'Incomplete capture' }).first(), 15_000);
        await hold(3000);
      }));
      if (!shown) throw new Error('no state shown');
    });

    // S10
    await scene('Call recording states in the Conversation tab', async () => {
      await closeZoom();
      const callC = opt.callCHex, callD = opt.callDHex;
      if (!callC && !callD) throw new Error('not seeded');
      await setCaption("A call's recording shows its status until it can play");
      let shown = 0;
      if (callC) shown += Number(await beat('call recording still uploading', async () => {
        const traceId = dashed(callC);
        await expect.poll(async () => (await voiceRecording(core.voiceProject, traceId))?.state ?? null,
          { timeout: 30_000, intervals: [2000, 5000] }).toBe('pending_upload');
        const drawer = await openTrace(core.voiceProject, traceId);
        const panel = await openConversation(drawer, 15_000);
        await point(panel.getByText('Uploading recording').first(), 15_000);
        await hold(3000);
      }));
      if (callD) shown += Number(await beat('call with two recordings', async () => {
        const traceId = dashed(callD);
        await expect.poll(async () => (await voiceRecording(core.voiceProject, traceId))?.state ?? null,
          { timeout: 30_000, intervals: [2000, 5000] }).toBe('rejected');
        const drawer = await openTrace(core.voiceProject, traceId);
        const panel = await openConversation(drawer, 15_000);
        await setCaption('A call with two different recordings is not guessed between');
        await point(panel.getByText('Recording unavailable').first(), 15_000);
        await hold(3000);
      }));
      if (!shown) throw new Error('no call state shown');
    });

    // S11, last: deleting the session denies this trace's media.
    await scene('Media after its session is deleted', async () => {
      await closeZoom();
      const voicemailHex = opt.voicemailHex, voicemail = opt.voicemail;
      if (!voicemailHex || !voicemail) throw new Error('not seeded');
      await gate(core.shopProject, [voicemail.occurrenceId], 'ready', 20_000);
      const traceId = dashed(voicemailHex);
      const sessions = await readAttachmentSessions(probe, core.shopProject, traceId);
      if (sessions.length !== 1) throw new Error(`sessions ${sessions.length}`);
      await setCaption('After a session is deleted, its media is no longer served');
      const drawer = await ensureSpan(core.shopProject, traceId, 'fetch_voicemail');
      const load = drawer.getByRole('button', { name: 'Load audio: Output audio' });
      await point(load);
      await hold(2000);
      const deleted = await actor.api.request('delete', SESSION(sessions[0].session_id));
      if (deleted.status !== 204) throw new Error(`delete ${deleted.status}`);
      await clickIt(load, 300);
      await expect(drawer.getByRole('status').filter({ hasText: 'Unavailable' }).first()).toBeVisible({ timeout: 15_000 });
      await hold(3000);
    });

    // S12
    await scene('End card', async () => {
      await setCaption('').catch(() => {});
      await page.setContent(filmCardHtml(FILM_TITLE, 'Media stays with the trace, the call and the step where it was used.', ''));
      await hold(4000);
    });
  } finally {
    // Counts only, so the next run shows whether seeding met the upload throttle.
    if (throttle.retries) testInfo.annotations.push({ type: 'film-throttle-retries',
      description: `${throttle.retries} retries, ${Math.round(throttle.waitedMs / 1000)} s waited` });
    const scenes = results.filter(r => !r.scene.startsWith('prep: ')).map(r => [r.scene, r.atSec]);
    await testInfo.attach('film-scenes', { contentType: 'application/json', body: JSON.stringify(results, null, 2) }).catch(() => {});
    await testInfo.attach('film-chapters', { contentType: 'application/json',
      body: JSON.stringify({ filmStartMs, firstAppFrameSec: chapters.firstAppFrameSec, scenes }, null, 2) }).catch(() => {});
    await api.dispose();
  }
});

// -------------------------------------------------------------------------------------------------
// FILM: Vapi and Retell voice calls. Untagged, like the walkthrough above, so the catalog ignores it.
// Unlike the walkthrough, its expects are hard: they are the runtime proof that provider-pulled calls
// still list, open, load their two tracks from the stereo file alone and play (both track positions
// move) in Observe Voice while attachments are enabled for the project.
// A provider pull reaches ClickHouse as one parentless CONVERSATION root carrying raw_log as a JSON
// string and gen_ai.system=<provider> (tracer/utils/observability_provider.py
// _export_provider_call_to_collector). The normalizers copy the recording URLs into
// conversation.recording.* (tracer/utils/vapi.py, tracer/utils/retell.py), and those attributes are
// all the player reads (TraceView._build_recording_dict). Shapes follow
// tracer/tests/fixtures/voice_baseline/vapi_call.json and _retell_basic_call in
// tracer/tests/test_voice_provider_consumers_data_shapes.py; only the values differ.
// The stack serves no audio, so this test's own page.route answers the recording URLs on a reserved
// example.com host, with CORS on (use-stereo-channels.js fetch()es the stereo file).
// -------------------------------------------------------------------------------------------------

const PROVIDER_VOICE_LIST = '/tracer/trace/list_voice_calls/';
const PROVIDER_MEDIA_HOST = 'recordings.example.com';
const VOICE_FILM_TITLE = 'Vapi and Retell calls';
const VOICE_FILM_SUBTITLE = 'Calls pulled from Vapi and Retell keep their recordings and transcripts in Observe.';
const VOICE_FILM_END = 'Vapi and Retell recordings and transcripts show as before.';
// Fictional 555-01xx numbers; none is a configured simulator number (tfc/settings/settings.py).
const VAPI_CUSTOMER_NUMBER = '+15550100142', VAPI_ASSISTANT_NUMBER = '+15550100199';
const RETELL_CUSTOMER_NUMBER = '+15550100187', RETELL_AGENT_NUMBER = '+15550100166';
const RETELL_AGENT_NAME = 'Acme billing agent';
const VAPI_SECONDS = 12, RETELL_SECONDS = 11.5;

/** One spoken turn, in seconds after the call starts. Plain text only: turns render through CellMarkdown. */
type ProviderTurn = { role: 'user' | 'bot' | 'agent'; content: string; start: number; end: number };
const VAPI_TURNS: readonly ProviderTurn[] = [
  { role: 'bot', content: 'Thanks for calling Acme support. How can I help you today?', start: 0.6, end: 2.8 },
  { role: 'user', content: 'My order has not arrived yet. It was due on Monday.', start: 3.4, end: 6.0 },
  { role: 'bot', content: 'I found it. It is out for delivery and arrives tomorrow before noon.', start: 6.6, end: 9.6 },
  { role: 'user', content: 'Great, thank you.', start: 10.2, end: 11.4 },
];
const RETELL_TURNS: readonly ProviderTurn[] = [
  { role: 'agent', content: 'Hi, this is Acme billing. What can I do for you?', start: 0.5, end: 2.6 },
  { role: 'user', content: 'I was charged twice for my last order.', start: 3.1, end: 5.4 },
  { role: 'agent', content: 'Sorry about that. I refunded the duplicate charge just now.', start: 6.0, end: 9.0 },
  { role: 'user', content: 'Perfect, thanks.', start: 9.6, end: 10.8 },
];
type ProviderUrls = { stereo: string; combined: string; customer: string; assistant: string };
type ProviderRecording = { stereo_url: string | null;
  mono: { combined_url: string | null; customer_url: string | null; assistant_url: string | null } };
type SeededProviderCall = { provider: 'vapi' | 'retell'; label: string; traceId: string; spanId: string; callId: string;
  turns: readonly ProviderTurn[]; urls: ProviderUrls; recording: ProviderRecording; phone: string; participant: string };
type ProviderCallRow = Record<string, unknown> & { id: string; trace_id: string; project_id: string;
  call_id: string | null; status: string };
type ProviderCallList = { results: ProviderCallRow[]; query_complete: boolean };
type ProviderCallDetail = { status: boolean; result: ProviderCallRow & { provider_call_id: string | null;
  recording_available: boolean; recording: ProviderRecording; recording_url: string | null;
  stereo_recording_url: string | null; transcript: { role: string; content: string }[];
  observation_span: { id: string; provider?: string | null; span_attributes?: Record<string, unknown> }[] } };

const providerUrls = (provider: 'vapi' | 'retell', callId: string): ProviderUrls => {
  const root = `https://${PROVIDER_MEDIA_HOST}/${provider}/${callId}`;
  return { stereo: `${root}/stereo.wav`, combined: `${root}/mono.wav`, customer: `${root}/customer.wav`,
    assistant: `${root}/assistant.wav` };
};
const isoAt = (ms: number) => new Date(ms).toISOString();
const round2 = (value: number) => Math.round(value * 100) / 100;
const dbl = (key: string, value: number): OtlpKeyValue => ({ key, value: { doubleValue: value } });

/** 16 kHz 16-bit PCM of a call: a voiced tone in every turn, silence between. Stereo puts the caller on
 * channel 0 and the assistant on channel 1, the layout use-stereo-channels.js expects for an outbound call. */
function callWav(seconds: number, turns: readonly ProviderTurn[], track: 'stereo' | 'combined' | 'customer' | 'assistant'): Buffer {
  const rate = 16_000, frames = Math.round(rate * seconds), channels = track === 'stereo' ? 2 : 1;
  const data = Buffer.alloc(frames * channels * 2), fade = rate * 0.02;
  const voice = (caller: boolean, i: number) => {
    const t = i / rate;
    const turn = turns.find(u => (u.role === 'user') === caller && t >= u.start && t < u.end);
    if (!turn) return 0;
    const envelope = Math.max(0, Math.min(1, ((t - turn.start) * rate) / fade, ((turn.end - t) * rate) / fade));
    const syllables = 0.55 + 0.45 * Math.sin(2 * Math.PI * 3.5 * (t - turn.start));
    const f = caller ? 330 : 220;
    return 7000 * envelope * syllables * (Math.sin(2 * Math.PI * f * t) + 0.35 * Math.sin(4 * Math.PI * f * t)) / 1.35;
  };
  for (let i = 0; i < frames; i += 1) {
    const customer = Math.round(voice(true, i)), assistant = Math.round(voice(false, i));
    if (track === 'stereo') {
      data.writeInt16LE(customer, i * 4);
      data.writeInt16LE(assistant, i * 4 + 2);
    } else {
      data.writeInt16LE(track === 'customer' ? customer : track === 'assistant' ? assistant : customer + assistant, i * 2);
    }
  }
  const header = Buffer.alloc(44);
  header.write('RIFF', 0); header.writeUInt32LE(36 + data.length, 4); header.write('WAVE', 8);
  header.write('fmt ', 12); header.writeUInt32LE(16, 16); header.writeUInt16LE(1, 20); header.writeUInt16LE(channels, 22);
  header.writeUInt32LE(rate, 24); header.writeUInt32LE(rate * channels * 2, 28); header.writeUInt16LE(channels * 2, 32);
  header.writeUInt16LE(16, 34); header.write('data', 36); header.writeUInt32LE(data.length, 40);
  return Buffer.concat([header, data]);
}

/** Retell word timings in seconds; the first word starts after 0 so the turn keeps its time. */
const retellWords = (turn: ProviderTurn) => {
  const words = turn.content.split(' '), step = (turn.end - turn.start) / words.length;
  return words.map((word, i) => ({ word, start: round2(turn.start + i * step), end: round2(turn.start + (i + 1) * step - 0.04) }));
};

/** A Vapi call object as the Vapi API returns it (voice_baseline/vapi_call.json), timed from `base`. */
function vapiCallLog(callId: string, base: number, urls: ProviderUrls) {
  const endedAt = base + VAPI_SECONDS * 1000;
  // Index 0 is the system prompt; every later user/bot message has a numeric epoch-ms time.
  const messages = [
    { role: 'system', message: 'You are the support assistant for Acme. Keep answers short and friendly.',
      time: base, secondsFromStart: 0, duration: 0 },
    ...VAPI_TURNS.map(t => ({ role: t.role, message: t.content, time: Math.round(base + t.start * 1000),
      endTime: Math.round(base + t.end * 1000), secondsFromStart: t.start, duration: Math.round((t.end - t.start) * 1000) })),
  ];
  const transcript = VAPI_TURNS.map(t => `${t.role === 'user' ? 'User' : 'AI'}: ${t.content}`).join('\n');
  const summary = 'The caller asked about a late order. It is out for delivery and arrives tomorrow.';
  return {
    id: callId, type: 'outboundPhoneCall', status: 'ended', assistantId: randomUUID(),
    createdAt: isoAt(base - 1500), startedAt: isoAt(base), endedAt: isoAt(endedAt), updatedAt: isoAt(endedAt + 4000),
    customer: { number: VAPI_CUSTOMER_NUMBER }, phoneNumber: { number: VAPI_ASSISTANT_NUMBER },
    endedReason: 'customer-ended-call', cost: 0.0612,
    costBreakdown: { stt: 0.009, llm: 0.0214, tts: 0.0158, vapi: 0.011, transport: 0.003, total: 0.0612 },
    analysis: { summary, successEvaluation: 'true' }, summary, transcript, messages,
    recordingUrl: urls.combined, stereoRecordingUrl: urls.stereo,
    artifact: {
      recording: { mono: { combinedUrl: urls.combined, customerUrl: urls.customer, assistantUrl: urls.assistant },
        stereoUrl: urls.stereo },
      recordingUrl: urls.combined, stereoRecordingUrl: urls.stereo, transcript, messages,
    },
  };
}

/** A Retell call object as the Retell API returns it (_retell_basic_call), timed from `base`. */
function retellCallLog(callId: string, base: number, urls: ProviderUrls) {
  const durationMs = Math.round(RETELL_SECONDS * 1000);
  return {
    call_id: callId, call_type: 'phone_call', direction: 'outbound', agent_id: `agent_${hex(12)}`,
    agent_name: RETELL_AGENT_NAME, call_status: 'ended',
    start_timestamp: base, end_timestamp: base + durationMs, duration_ms: durationMs,
    from_number: RETELL_AGENT_NUMBER, to_number: RETELL_CUSTOMER_NUMBER,
    recording_url: urls.combined, recording_multi_channel_url: urls.stereo, disconnection_reason: 'user_hangup',
    call_analysis: { call_summary: 'The customer was charged twice. The agent refunded the duplicate charge.',
      user_sentiment: 'Positive', call_successful: true },
    call_cost: { stt_cost: 0.9, llm_cost: 2.1, tts_cost: 1.6, combined_cost: 4.6 },
    transcript: RETELL_TURNS.map(t => `${t.role === 'user' ? 'User' : 'Agent'}: ${t.content}`).join('\n'),
    transcript_with_tool_calls: RETELL_TURNS.map(t => ({ role: t.role, content: t.content, words: retellWords(t) })),
  };
}

/** Every key path in a response that names the attachment tier: fi.attachment.* or recording_attachment. */
function attachmentKeys(value: unknown, path = ''): string[] {
  if (Array.isArray(value)) return value.flatMap((item, i) => attachmentKeys(item, `${path}[${i}]`));
  if (!value || typeof value !== 'object') return [];
  return Object.entries(value as Record<string, unknown>).flatMap(([key, item]) => [
    ...(key.startsWith('fi.attachment') || key === 'recording_attachment' ? [`${path}.${key}`] : []),
    ...attachmentKeys(item, `${path}.${key}`),
  ]);
}

/** The walkthrough's readVisibleText, copied unchanged (that test keeps it as a closure). */
function filmReadVisibleText(page: ReturnType<Locator['page']>): Promise<string[]> {
  return page.evaluate(() => {
    // Everything used here is defined here: this function runs in the page, not in Node.
    const band = document.getElementById('__film_caption');
    const bandBox = band && getComputedStyle(band).display !== 'none' ? band.getBoundingClientRect() : null;
    const underBand = (x: number, y: number) => bandBox !== null
      && x >= bandBox.left && x <= bandBox.right && y >= bandBox.top && y <= bandBox.bottom;
    const styles = new Map<Element, CSSStyleDeclaration>();
    const css = (el: Element): CSSStyleDeclaration => {
      let s = styles.get(el);
      if (!s) { s = getComputedStyle(el); styles.set(el, s); }
      return s;
    };
    const alphas = new Map<Element, number>();
    const alpha = (el: Element | null): number => {
      if (!el) return 1;
      const known = alphas.get(el);
      if (known !== undefined) return known;
      const own = Number(css(el).opacity);
      const value = (Number.isFinite(own) ? own : 1) * alpha(el.parentElement);
      alphas.set(el, value);
      return value;
    };
    const covers = new Map<Element, boolean>();
    const opaque = (el: Element): boolean => {
      const known = covers.get(el);
      if (known !== undefined) return known;
      const m = /^rgba?\(([^)]*)\)$/.exec(css(el).backgroundColor.trim());
      const parts = m ? m[1].split(/[\s,/]+/).filter(Boolean) : [];
      const a = parts.length === 3 ? 1
        : parts.length === 4 ? (parts[3].endsWith('%') ? parseFloat(parts[3]) / 100 : Number(parts[3])) : 0;
      const value = Number.isFinite(a) && a * alpha(el) >= 0.9;
      covers.set(el, value);
      return value;
    };
    type Box = { left: number; top: number; right: number; bottom: number };
    const meet = (a: Box, b: Box): Box => ({ left: Math.max(a.left, b.left), top: Math.max(a.top, b.top),
      right: Math.min(a.right, b.right), bottom: Math.min(a.bottom, b.bottom) });
    const empty = (b: Box) => b.right - b.left < 1 || b.bottom - b.top < 1;
    const same = (a: Box, b: Box) => a.left === b.left && a.top === b.top && a.right === b.right && a.bottom === b.bottom;
    const view: Box = { left: 0, top: 0, right: innerWidth, bottom: innerHeight };
    const NO_CLIP_DISPLAY = /^(inline|contents|table-(row|column|header|footer)(-group)?)$/;
    const clips = new Map<Element, Box>();
    const clipOf = (el: Element): Box => {
      const known = clips.get(el);
      if (known) return known;
      let box = view;
      let mode = '';
      for (let a: Element | null = el; a; a = a.parentElement) {
        if (a === document.body || a === document.documentElement) break;
        const s = css(a);
        if (a !== el && mode === 'fixed') break;
        if (a !== el && mode === 'absolute' && s.position === 'static') continue;
        if (!NO_CLIP_DISPLAY.test(s.display) && (s.overflowX !== 'visible' || s.overflowY !== 'visible')) {
          const r = a.getBoundingClientRect();
          const left = r.left + a.clientLeft, top = r.top + a.clientTop;
          const cutX = s.overflowX !== 'visible', cutY = s.overflowY !== 'visible';
          box = meet(box, {
            left: cutX ? left : -Infinity, right: cutX ? left + a.clientWidth : Infinity,
            top: cutY ? top : -Infinity, bottom: cutY ? top + a.clientHeight : Infinity,
          });
        }
        mode = s.position;
      }
      clips.set(el, box);
      return box;
    };
    const SAMPLES: [number, number][] = [[0.5, 0.5], [0.15, 0.5], [0.85, 0.5], [0.5, 0.2], [0.5, 0.8]];
    const seen = (el: Element, boxes: ArrayLike<DOMRect>) => {
      const style = css(el);
      if (style.visibility !== 'visible' || alpha(el) < 0.05) return false;
      const passThrough = style.pointerEvents === 'none';
      const clip = clipOf(el);
      const clipped: Box[] = [], unclipped: Box[] = [];
      for (const r of Array.from(boxes)) {
        const inView = meet(r, view);
        if (empty(inView)) continue;
        const inClip = meet(inView, clip);
        if (!empty(inClip)) clipped.push(inClip);
        if (empty(inClip) || !same(inClip, inView)) unclipped.push(inView);
      }
      for (const b of [...clipped, ...unclipped]) {
        const w = b.right - b.left, h = b.bottom - b.top;
        const points: [number, number][] = [[b.left + Math.min(4, w / 2), b.top + h / 2]];
        for (const [fx, fy] of SAMPLES) points.push([b.left + w * fx, b.top + h * fy]);
        for (const [x, y] of points) {
          if (underBand(x, y)) continue;
          if (passThrough) return true;
          for (const layer of document.elementsFromPoint(x, y)) {
            if (layer === el || el.contains(layer)) return true;
            if (layer.contains(el)) continue;
            if (opaque(layer)) break;
          }
        }
      }
      return false;
    };
    const out: string[] = [];
    const range = document.createRange();
    const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      const el = n.parentElement, text = n.textContent || '';
      if (!el || !text.trim() || el.closest('#__film_caption')) continue;
      range.selectNodeContents(n);
      if (seen(el, range.getClientRects())) out.push(text);
    }
    for (const el of Array.from(document.querySelectorAll<HTMLInputElement | HTMLTextAreaElement>('input, textarea'))) {
      if (el.closest('#__film_caption') || (!el.value && !el.placeholder) || !seen(el, el.getClientRects())) continue;
      if (el.value) out.push(el.value);
      if (el.placeholder) out.push(el.placeholder);
    }
    return out;
  });
}

/** Init script, observation only: keeps every media element the app starts playing in window.__filmPlayed,
 * so the test can read the playback position of elements that are never attached to the DOM. Both players
 * play through HTMLMediaElement: MultiTrackAudioPlayer hands its own Audio elements to the tracks, and
 * CustomAudioPlayer uses the MediaElement backend. */
function filmMediaPlayInit() {
  const played = new Set<HTMLMediaElement>();
  (window as unknown as { __filmPlayed: Set<HTMLMediaElement> }).__filmPlayed = played;
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function filmPlay(this: HTMLMediaElement) {
    played.add(this);
    return play.call(this);
  };
}

test('FILM: Vapi and Retell voice calls', async ({ page, actor, probe }, testInfo) => {
  // Seed 30 s + two CH waits up to 90 s each + list reloads up to 180 s + two calls at up to ~215 s each
  // (detail 60 s, decode 60 s, turn checks, holds, play check 15 s, close 15 s) + cards: inside 15 minutes.
  test.setTimeout(900_000);
  page.setDefaultTimeout(30_000);
  await page.addInitScript(filmCursorInit);
  await page.addInitScript(filmCaptionInit);
  await page.addInitScript(filmMediaPlayInit);
  const appOrigin = new URL(E2E.attachmentsAppUrl).origin;

  // ---- film guard and presentation, copied from the walkthrough (its closures cannot be imported) ----
  const filmLiterals = [actor.apiKey, actor.secretKey, actor.tokens.access, actor.tokens.refresh, actor.email, actor.password]
    .filter((v): v is string => typeof v === 'string' && v.length >= 8);
  const guard = async () => {
    const url = new URL(page.url());
    const allowed = url.protocol === 'about:' || (url.origin === appOrigin
      && /^\/dashboard\/observe\/[0-9a-f-]{36}\/(llm-tracing|voice\/[0-9a-f-]{36})\/?$/.test(url.pathname));
    let visibleText: string[] | null = await filmReadVisibleText(page).catch(() => null);
    if (visibleText === null) {
      await page.waitForTimeout(500);
      visibleText = await filmReadVisibleText(page).catch(() => null);
    }
    const rules: string[] = [];
    if (!allowed) rules.push('route');
    if (visibleText === null) rules.push('unreadable');
    else {
      if (visibleText.some(t => FILM_FORBIDDEN.test(t))) rules.push('pattern');
      if (visibleText.some(t => filmLiterals.some(v => t.includes(v)))) rules.push('literal');
    }
    if (rules.length) {
      await page.setContent(filmCardHtml(VOICE_FILM_TITLE, '', '')).catch(() => {});
      testInfo.annotations.push({ type: 'film-guard-tripped', description: `rule: ${rules.join('+')}` });
      throw new FilmGuardTrip('film guard tripped');
    }
  };
  let lastCaption = '';
  const setCaption = async (text: string) => {
    if (text.length > 92) throw new Error(`caption longer than one line (${text.length})`);
    if (FILM_CAPTION_BANNED.test(text)) throw new Error('caption wording');
    lastCaption = text;
    await page.evaluate((t: string) => {
      try { sessionStorage.setItem('__film_caption', t); } catch { /* opaque origin */ }
      const el = document.getElementById('__film_caption');
      if (el) { el.textContent = t; el.style.display = t ? 'flex' : 'none'; }
    }, text);
  };
  const cardFoot = async (line: string) => {
    await page.evaluate((text: string) => {
      const el = document.querySelector<HTMLElement>('.foot');
      if (el) el.innerText = text;
    }, `${FILM_FOOT}\n${line}`).catch(() => {});
  };
  const hold = async (ms = 2500) => { await guard(); await page.waitForTimeout(ms); };
  const glide = async (l: Locator, timeout = UI_READY) => {
    await l.waitFor({ state: 'visible', timeout });
    await l.evaluate(el => el.scrollIntoView({ behavior: 'smooth', block: 'center' }));
    await page.waitForTimeout(500);
    const b = await l.boundingBox();
    if (b) await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2, { steps: 15 });
    await page.waitForTimeout(350);
  };
  const point = async (l: Locator, timeout = UI_READY) => {
    await l.waitFor({ state: 'visible', timeout });
    await l.evaluate(el => el.scrollIntoView({ behavior: 'smooth', block: 'center' }));
    await page.waitForTimeout(500);
    const b = await l.boundingBox();
    if (b) await page.mouse.move(Math.max(4, b.x - 22), b.y + Math.min(b.height / 2, 12), { steps: 15 });
    await page.waitForTimeout(350);
  };
  const clickIt = async (l: Locator, after = 1800, timeout = UI_READY) => { await glide(l, timeout); await l.click(); await hold(after); };
  /** A cosmetic moment only: a miss is annotated and filmed past. Proof never goes in here. */
  const beat = async (what: string, body: () => Promise<void>) => {
    try {
      await body();
    } catch (e) {
      if (e instanceof FilmGuardTrip) throw e;
      testInfo.annotations.push({ type: 'film-beat-skipped', description: `${what}: ${filmErrorLine(e)}` });
      await guard();
    }
  };
  /** How many media elements started since the last forgetPlayed() are past `from` seconds (filmMediaPlayInit). */
  const tracksPast = (from: number) => page.evaluate((s: number) => {
    const played = (window as unknown as { __filmPlayed?: Set<HTMLMediaElement> }).__filmPlayed;
    return played ? Array.from(played).filter(m => m.currentTime > s).length : -1;
  }, from);
  const forgetPlayed = () => page.evaluate(() => {
    (window as unknown as { __filmPlayed?: Set<HTMLMediaElement> }).__filmPlayed?.clear();
  });

  // ---- recording media: answered by this test only, per exact URL; anything else on the host is aborted ----
  const media = new Map<string, Buffer>();
  const hits = new Map<string, number>();
  await page.route(url => url.hostname === PROVIDER_MEDIA_HOST, async route => {
    const req = route.request();
    const cors = { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Headers': '*' };
    if (req.method() === 'OPTIONS') { await route.fulfill({ status: 204, headers: cors }); return; }
    hits.set(req.url(), (hits.get(req.url()) ?? 0) + 1);
    const body = media.get(req.url());
    if (!body) { await route.abort('addressunreachable'); return; }
    await route.fulfill({ status: 200, body, headers: { ...cors, 'Content-Type': 'audio/wav', 'Cache-Control': 'no-store' } });
  });

  const api = await newBackendRequest({ baseURL: E2E.apiUrl });
  const otlpCfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey };
  const observed: { list: ProviderCallList | null; details: Record<string, ProviderCallDetail> } = { list: null, details: {} };
  try {
    // The video starts with the page, so seeding below is filmed as this card.
    await page.setContent(filmCardHtml(VOICE_FILM_TITLE, VOICE_FILM_SUBTITLE, FILM_FOOT));
    await hold(1500);
    await cardFoot('Preparing sample calls…');

    // ---- seed: one simulator-source project (it renders the Call Logs grid), attachments enabled ----
    const tag = `${testInfo.workerIndex}${Date.now().toString(36).slice(-4)}`;
    const projectName = `Acme voice support ${tag}`;
    const created = await actor.api.post<{ result: { project_id: string; name: string } }>(PROJECT, {
      name: projectName, model_type: 'GenerativeLLM', trace_type: 'observe', source: 'simulator',
    });
    expect(created.result.name).toBe(projectName);
    const projectId = created.result.project_id;
    const optIn = await actor.api.post<{ project_id: string }>(SCOPE_OPT_IN, { project_id: projectId });
    expect(optIn.project_id).toBe(projectId);

    const vapiId = randomUUID(), retellId = `call_${hex(16)}`;
    const vapiUrls = providerUrls('vapi', vapiId), retellUrls = providerUrls('retell', retellId);
    const vapi: SeededProviderCall = { provider: 'vapi', label: 'Vapi', traceId: '', spanId: hex(8), callId: vapiId,
      turns: VAPI_TURNS, urls: vapiUrls, phone: VAPI_CUSTOMER_NUMBER, participant: VAPI_CUSTOMER_NUMBER,
      recording: { stereo_url: vapiUrls.stereo, mono: { combined_url: vapiUrls.combined,
        customer_url: vapiUrls.customer, assistant_url: vapiUrls.assistant } } };
    const retell: SeededProviderCall = { provider: 'retell', label: 'Retell', traceId: '', spanId: hex(8), callId: retellId,
      turns: RETELL_TURNS, urls: retellUrls, phone: RETELL_CUSTOMER_NUMBER, participant: RETELL_AGENT_NAME,
      recording: { stereo_url: retellUrls.stereo, mono: { combined_url: retellUrls.combined,
        customer_url: null, assistant_url: null } } };
    const vapiHex = hex(16), retellHex = hex(16);
    vapi.traceId = dashed(vapiHex);
    retell.traceId = dashed(retellHex);
    media.set(vapiUrls.stereo, callWav(VAPI_SECONDS, VAPI_TURNS, 'stereo'));
    media.set(vapiUrls.combined, callWav(VAPI_SECONDS, VAPI_TURNS, 'combined'));
    media.set(vapiUrls.customer, callWav(VAPI_SECONDS, VAPI_TURNS, 'customer'));
    media.set(vapiUrls.assistant, callWav(VAPI_SECONDS, VAPI_TURNS, 'assistant'));
    media.set(retellUrls.stereo, callWav(RETELL_SECONDS, RETELL_TURNS, 'stereo'));
    media.set(retellUrls.combined, callWav(RETELL_SECONDS, RETELL_TURNS, 'combined'));

    const vapiBase = Date.now() - 90_000, retellBase = Date.now() - 45_000;
    // Never fi.attachment.* here: these calls carry legacy provider URLs only.
    const conversationRoot = (call: SeededProviderCall, durationS: number, endedReason: string, rawLog: unknown) => [
      str('fi.span.kind', 'CONVERSATION'), str('gen_ai.span.kind', 'CONVERSATION'), str('gen_ai.system', call.provider),
      str('raw_log', JSON.stringify(rawLog)), str('call.status', 'ended'), dbl('call.duration', durationS),
      str('ended_reason', endedReason), str('call.participant_phone_number', call.phone),
      str('conversation.recording.mono.combined', call.urls.combined), str('conversation.recording.stereo', call.urls.stereo),
    ];
    // A real Vapi span also names the assistant's LLM provider, which the collector ranks first for the
    // provider column; process_raw_logs then falls back to gen_ai.system (observability_providers.py).
    const vapiAttrs = [...conversationRoot(vapi, VAPI_SECONDS, 'customer-ended-call', vapiCallLog(vapiId, vapiBase, vapiUrls)),
      str('gen_ai.provider.name', 'openai'), str('gen_ai.request.model', 'gpt-4o-mini'), str('vapi.call_id', vapiId),
      str('conversation.recording.mono.customer', vapiUrls.customer),
      str('conversation.recording.mono.assistant', vapiUrls.assistant)];
    // Retell: gen_ai.system alone names the provider (no gen_ai.provider.name, no llm.system).
    const retellAttrs = conversationRoot(retell, RETELL_SECONDS, 'user_hangup', retellCallLog(retellId, retellBase, retellUrls));
    await sendOtlpExport(api, otlpCfg, { resourceSpans: [{ resource: filmResource(projectName), scopeSpans: [
      { scope: { name: 'vapi-call-log' }, spans: [{ ...spanAt(vapiHex, vapi.spanId, 'Vapi Call Log', vapiBase, 0,
        VAPI_SECONDS * 1000, vapiAttrs), status: { code: 1 } }] }] }] });
    await sendOtlpExport(api, otlpCfg, { resourceSpans: [{ resource: filmResource(projectName), scopeSpans: [
      { scope: { name: 'retell-call-log' }, spans: [{ ...spanAt(retellHex, retell.spanId, 'Retell Call Log', retellBase, 0,
        RETELL_SECONDS * 1000, retellAttrs), status: { code: 1 } }] }] }] });
    const calls = [vapi, retell];
    await testInfo.attach('voice-film-seed', { contentType: 'application/json', body: JSON.stringify({ projectId, projectName,
      calls: calls.map(c => ({ provider: c.provider, traceId: c.traceId, spanId: c.spanId, callId: c.callId, urls: c.urls })) }, null, 2) });

    // ---- both conversation roots live in ClickHouse before any app frame ----
    await cardFoot('Processing the sample calls…');
    for (const call of calls) {
      await expect.poll(() => probe.ch<{ id: string; project_id: string }>(
        `SELECT id,project_id FROM spans FINAL
         WHERE trace_id={t:String} AND observation_type='conversation'
           AND parent_span_id='' AND is_deleted=0 ORDER BY id`, { t: call.traceId }),
      { timeout: 90_000, intervals: [1000, 2000, 5000] }).toStrictEqual([{ id: call.spanId, project_id: projectId }]);
    }

    // ---- the Call Logs list, as the browser read it ----
    const listProject = (req: Request) => {
      if (req.method() === 'GET') return new URL(req.url()).searchParams.get('project_id');
      try { return (req.postDataJSON() as { project_id?: string } | null)?.project_id ?? null; } catch { return null; }
    };
    const listUrl = `${E2E.attachmentsAppUrl}/dashboard/observe/${projectId}/llm-tracing`;
    await setCaption('Call logs: one Vapi call and one Retell call in the same project');
    await expect(async () => {
      const [response] = await Promise.all([
        page.waitForResponse(r => new URL(r.url()).pathname === PROVIDER_VOICE_LIST && r.request().method() !== 'OPTIONS'
          && listProject(r.request()) === projectId, { timeout: UI_READY }),
        page.goto(listUrl),
      ]);
      if (lastCaption) await setCaption(lastCaption);
      expect(response.status()).toBe(200);
      const body = await response.json() as ProviderCallList;
      expect(body.results.map(r => r.trace_id).sort()).toStrictEqual([vapi.traceId, retell.traceId].sort());
      observed.list = body;
    }).toPass({ timeout: 180_000, intervals: [5_000, 10_000] });
    // First read of the Call Logs page; outside toPass, which would catch a FilmGuardTrip and retry.
    await guard();
    const list = observed.list;
    if (!list) throw new Error('no voice list read');
    // Proof: each call is listed as its own provider's processor reads it (Vapi: id, customer.number;
    // Retell: call_id, to_number, agent_name), with its recording URL and without the heavy detail keys.
    expect(list.query_complete).toBe(true);
    for (const call of calls) {
      const row = list.results.find(r => r.trace_id === call.traceId);
      expect(row).toBeTruthy();
      expect(row).toMatchObject({ id: call.traceId, project_id: projectId, call_id: call.callId, status: 'completed',
        phone_number: call.phone, customer_name: call.participant, recording_url: call.urls.combined });
      expect(['recording', 'transcript', 'raw_log'].filter(key => key in row!)).toStrictEqual([]);
      expect(attachmentKeys(row)).toStrictEqual([]);
    }
    await expect(page.locator('.clean-data-table:visible .ag-row [col-id="status"]')).toHaveCount(2, { timeout: UI_READY });
    await hold(2500);
    await beat('point at the call rows', async () => {
      await point(page.locator('.clean-data-table:visible .ag-row [col-id="status"]').first(), 10_000);
      await hold(2500);
    });

    // ---- one call: open from its own row, prove the detail and the drawer, play, close ----
    const checkDetail = (call: SeededProviderCall, body: ProviderCallDetail) => {
      expect(body.status).toBe(true);
      const r = body.result;
      expect({ id: r.id, trace_id: r.trace_id, project_id: r.project_id, call_id: r.call_id,
        provider_call_id: r.provider_call_id, status: r.status }).toStrictEqual({ id: call.traceId, trace_id: call.traceId,
        project_id: projectId, call_id: call.callId, provider_call_id: call.callId, status: 'completed' });
      // The recording URL fields are kept as seeded.
      expect(r.recording_available).toBe(true);
      expect(r.recording).toStrictEqual(call.recording);
      expect(r.recording_url).toBe(call.urls.combined);
      expect(r.stereo_recording_url).toBe(call.urls.stereo);
      expect(r.transcript.map(t => [t.role, t.content])).toStrictEqual(call.turns.map(t => [t.role, t.content]));
      // Attachments are on for the project, yet a call with no attachment rows gets no projection at all.
      expect('recording_attachment' in r).toBe(false);
      expect(r.observation_span.filter(o => 'attachments' in o).map(o => o.id)).toStrictEqual([]);
      expect(attachmentKeys(body)).toStrictEqual([]);
    };
    const showCall = async (call: SeededProviderCall, words: { player: string; transcript: string; play: string }) => {
      await setCaption(words.player);
      const index = list.results.findIndex(r => r.trace_id === call.traceId);
      expect(index).toBeGreaterThanOrEqual(0);
      const cell = page.locator(`.clean-data-table:visible .ag-row[row-index="${index}"] [col-id="status"]`);
      await glide(cell);
      const [response] = await Promise.all([
        page.waitForResponse(r => {
          const url = new URL(r.url());
          return url.pathname === VOICE_DETAIL && r.request().method() === 'GET'
            && url.searchParams.get('trace_id') === call.traceId && url.searchParams.get('project_id') === projectId;
        }, { timeout: UI_READY }),
        cell.click(),
      ]);
      expect(response.status()).toBe(200);
      const detail = await response.json() as ProviderCallDetail;
      observed.details[call.provider] = detail;
      checkDetail(call, detail);

      // The drawer is bound to this call by its provider call id in the header.
      const drawer = page.locator('.MuiDrawer-paper:visible').filter({ has: page.getByText(call.callId, { exact: true }) });
      await expect(drawer).toHaveCount(1, { timeout: UI_READY });
      await guard();
      await expect(drawer.getByRole('tab', { name: 'Transcript', exact: true })).toHaveAttribute('aria-selected', 'true',
        { timeout: UI_READY });
      await expect(drawer.getByText('Recording', { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      // Enabled once a player is ready. That alone does not say which file fed it: a failed stereo split
      // falls back to the mono files (Vapi) or to the single-track bar, whose button is never disabled
      // (Retell). The stereo-only fetch check after play below is the proof of the two-track split.
      const playPause = drawer.getByRole('button', { name: 'play-pause', exact: true });
      await expect(playPause).toBeEnabled({ timeout: UI_READY });
      await guard();
      for (const copy of [/painting sound waves/i, /recording unavailable/i, /no recording found/i])
        await expect(drawer.getByText(copy)).toHaveCount(0);
      for (const turn of call.turns)
        await expect(drawer.getByText(turn.content, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      await expect(drawer.getByRole('button', { name: 'Copy turn', exact: true })).toHaveCount(call.turns.length);
      await expect(page.getByText(PROVIDER_MEDIA_HOST)).toHaveCount(0);
      await hold(2000);

      await beat(`${call.label} player`, async () => {
        await point(drawer.getByText('Recording', { exact: true }).first(), 10_000);
        await hold(3000);
      });
      await setCaption(words.transcript);
      await beat(`${call.label} transcript`, async () => {
        await point(drawer.getByText(call.turns[0].content, { exact: true }).first(), 10_000);
        await hold(2000);
        await point(drawer.getByText(call.turns[call.turns.length - 1].content, { exact: true }).first(), 10_000);
        await hold(2000);
      });
      await setCaption(words.play);
      // Proof, outside any beat: play starts both tracks and both positions move past half a second.
      await forgetPlayed();
      await clickIt(playPause, 2500, 10_000);
      await expect.poll(() => tracksPast(0.5), { timeout: 15_000, intervals: [250, 500, 1000] })
        .toBeGreaterThanOrEqual(2);
      await hold(1500);
      await beat(`pause the ${call.label} recording`, async () => {
        await playPause.click();
        await hold(1500);
      });
      // Proof that the tracks came from the stereo file alone. The split loads only blob: URLs
      // (use-stereo-channels.js) and the download button fetches only on click, so any hit on the mono
      // files means a fallback player. Checked late: the single-track fallback can fetch after its play
      // button already shows.
      for (const u of [call.urls.combined, call.urls.customer, call.urls.assistant])
        expect(hits.get(u) ?? 0, `${call.label} fallback fetches`).toBe(0);
      expect(hits.get(call.urls.stereo) ?? 0, `${call.label} stereo fetches`).toBeGreaterThan(0);
      // Closed for real, so the next call's player cannot be this one still on screen.
      await clickIt(drawer.getByRole('button', { name: 'Close', exact: true }).first(), 1200);
      await expect(page.locator('.MuiDrawer-paper:visible').getByRole('button', { name: 'play-pause', exact: true }))
        .toHaveCount(0, { timeout: 15_000 });
    };

    await showCall(vapi, {
      player: 'Vapi call: its recording loads as two tracks, caller and assistant',
      transcript: 'Vapi call: the transcript from the Vapi call log, one row per turn',
      play: 'Play runs the Vapi recording; the position moves along both tracks',
    });
    await showCall(retell, {
      player: 'Retell call: its recording loads the same way, caller and agent',
      transcript: 'Retell call: the transcript from the Retell call log, one row per turn',
      play: 'Play runs the Retell recording; the position moves along both tracks',
    });

    await setCaption('').catch(() => {});
    await page.setContent(filmCardHtml(VOICE_FILM_TITLE, VOICE_FILM_END, ''));
    await hold(4000);
  } catch (e) {
    // Cut to a neutral card at once, so whatever the failure left on screen is not filmed further.
    if (!(e instanceof FilmGuardTrip)) {
      // Read the last app frame first: a trip there annotates itself; the original error is rethrown below.
      await guard().catch(() => {});
      await page.setContent(filmCardHtml(VOICE_FILM_TITLE, '', '')).catch(() => {});
      testInfo.annotations.push({ type: 'film-failed', description: filmErrorLine(e) });
    }
    throw e;
  } finally {
    await testInfo.attach('voice-film-responses', { contentType: 'application/json',
      body: JSON.stringify(observed, null, 2) }).catch(() => {});
    await testInfo.attach('voice-film-media-requests', { contentType: 'application/json',
      body: JSON.stringify(Object.fromEntries(hits), null, 2) }).catch(() => {});
    await api.dispose();
  }
});
