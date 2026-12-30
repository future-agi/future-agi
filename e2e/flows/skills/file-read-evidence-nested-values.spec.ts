import { createHash, randomBytes } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  sendOtlpExport, type OtlpEvent, type OtlpExport, type OtlpJsonValue, type OtlpKeyValue, type OtlpSpan,
} from '../../lib/otlp';
import { POLL, spanAttributes } from '../../lib/state-probe';

// Skill file-read evidence may leave its namespace only as bounded ordinals and
// counts. The collector holds it to that wherever it is nested in an attribute
// value: fi-collector/pkg/adapter/file_read_holders.go, called from adapter.go
// Split for span attributes and from converter.go for event and resource
// attributes. The span's own keys are held by adapter.go validFileReadValue. The
// Observe reads take the namespace out again on read
// (futureagi/tracer/utils/skill_files_read.py stored_file_attributes), so the
// TrajectDB rows are what show the collector's work. On unqualified spans, a
// span event keeps its non-evidence attributes and cleaned fi / fi.skill
// containers while dropping fi.skill.files_read evidence.
const ORDINAL = 'fi.skill.files_read.ordinal';
const UNMANAGED = 'fi.skill.files_read.unmanaged_count';
const DROPPED = 'fi.skill.files_read.dropped_count';
const PATH = 'fi.skill.files_read.path'; // neither an ordinal nor a count: never stored
const EVENT_KEPT = 'fi.capture.missing_reason';
const MAX_ENTRIES = 32; // ordinals in one list (validJSONFileReadValue)
const MAX_ORDINAL = 999_999;
const MAX_COUNT = 2_147_483_647; // math.MaxInt32
const TEXT_LAYERS = 2; // holder text is read as JSON text at most twice (readJSONObject)
const MAX_UNESCAPES = 16; // JSON escape layers resolved (maxUnescapes)
const MAX_ESCAPED_LENGTH = 1 << 20; // longest text with escapes that is resolved (maxEscapedLength)
// The keys whose value can hold the namespace nested inside it (isFileReadHolder).
const HOLDERS = ['fi', 'fi.skill', 'eval_attributes'];
const LONG_TEXT = 4096;
// The two reads the Observe trace drawer makes (frontend getTrace / getObservationSpan).
const TRACE_DETAIL = (id: string) => `/tracer/trace/${id}/`;
const SPAN_DETAIL = (id: string) => `/tracer/observation-span/${id}/`;
// Raw rows: attributes_extra is a String column, so it holds the collector's JSON as written.
const SPANS = `SELECT id, attributes, attributes_extra AS extra, toString(events) AS span_events,
  resource_attrs AS resource FROM spans FINAL WHERE trace_id IN ({a:String}, {b:String}) ORDER BY id`;

type Values = Record<string, OtlpJsonValue>;
type Attributes = Record<string, unknown>;
interface Case {
  name: string;
  attributes: Values;
  events?: OtlpEvent[];
  /** Holder and file-read keys of the string and number attributes and attributes_extra, and event attributes, as stored. */
  stored: { string: Attributes; number: Attributes; extra: Attributes; events: Attributes[] };
  /** Holder and file-read keys of span_attributes, and event attributes, in both detail responses. */
  read: { attributes: Attributes; events: Attributes[] };
}
interface SeedTrace { resource: Values; members: Case[] }
interface StoredRow {
  id: string;
  attributes: Attributes;
  extra: string;
  span_events: string;
  resource: string;
}
interface DetailSpan { id: string; span_attributes: Attributes; span_events: { attributes: Attributes }[] }
interface DetailEntry { observation_span: DetailSpan; children: DetailEntry[] }

const str = (value: string): OtlpJsonValue => ({ stringValue: value });
// intValue, not sendTrace's doubleValue: only an integer can be an ordinal or a count.
const int = (value: number): OtlpJsonValue => ({ intValue: String(value) });
const list = (...values: OtlpJsonValue[]): OtlpJsonValue => ({ arrayValue: { values } });
const pairs = (values: Values): OtlpKeyValue[] => Object.entries(values).map(([key, value]) => ({ key, value }));
const map = (values: Values): OtlpJsonValue => ({ kvlistValue: { values: pairs(values) } });
const ints = (values: number[]) => list(...values.map(int));
/** `count` distinct ordinals ending at `last`. */
const ordinals = (count: number, last = MAX_ORDINAL) =>
  Array.from({ length: count }, (_, index) => last - count + 1 + index);
/** `value` as JSON text, that text again as JSON text, and so on: `layers` encodings in all. */
function jsonLayers(value: unknown, layers: number): string {
  let text = JSON.stringify(value);
  for (let layer = 1; layer < layers; layer++) text = JSON.stringify(text);
  return text;
}
/** The \uXXXX escape of one character, `layers` deep: each layer escapes the backslash of the one below. */
const escapedChar = (code: string, layers: number) => `${'\\'.repeat(2 ** (layers - 1))}u${code}`;
/** Text of exactly `length` characters whose one escape (A) names nothing. */
const escapedText = (length: number) => `\\u0041${'a'.repeat(length - 6)}`;
/** JSON text as Go's encoding/json writes a map: keys in byte order, compact, HTML not escaped. */
const goJson = (value: unknown) => JSON.stringify(value, (_key, item: unknown) =>
  item && typeof item === 'object' && !Array.isArray(item)
    ? Object.fromEntries(Object.entries(item).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)))
    : item);
/** Long text compares by length and digest, so a failure prints a short diff. */
const shown = (value: unknown) => (typeof value === 'string' && value.length > LONG_TEXT
  ? { length: value.length, sha256: createHash('sha256').update(value).digest('hex') } : value);
const isEvidenceKey = (key: string) => key === 'fi.skill.files_read' || key.startsWith('fi.skill.files_read.');
/** The holder and file-read keys of an attribute map: every key this flow sends on the span.
 *  TrajectDB copies the resource's own keys among the span's attributes, where the span's own
 *  value wins; a copy, which equals the resource's value, is not the span's and is left out. */
const holders = (attributes: Attributes, resource: Attributes): Attributes => Object.fromEntries(
  Object.entries(attributes).filter(([key, value]) => (HOLDERS.includes(key) || isEvidenceKey(key))
    && !(Object.hasOwn(resource, key) && resource[key] === value)).map(([key, value]) => [key, shown(value)]));
const storedHolders = (row: StoredRow) => {
  const { attrs_string, attrs_number } = spanAttributes(row.attributes);
  const resource = JSON.parse(row.resource) as Attributes;
  return {
    string: holders(attrs_string, resource),
    number: holders(attrs_number, resource),
    extra: holders(JSON.parse(row.extra) as Attributes, {}),
    events: (JSON.parse(row.span_events) as { attributes: Attributes }[]).map(event => event.attributes),
  };
};
const readHolders = (span: DetailSpan, resource: Attributes) => ({
  attributes: holders(span.span_attributes, resource),
  events: span.span_events.map(event => event.attributes),
});
const walk = (entries: DetailEntry[]): DetailSpan[] =>
  entries.flatMap(entry => [entry.observation_span, ...walk(entry.children)]);

/** One trace at each limit the collector reads holders to, one trace one past each. */
function cases(marker: string, kept: string, at: string): { limit: SeedTrace; past: SeedTrace } {
  const ords = ordinals(MAX_ENTRIES);
  const nothing = { stored: { string: {}, number: {}, extra: {}, events: [] }, read: { attributes: {}, events: [] } };
  // A file-read entry as an emitter could nest it: under fi.skill (or fi > skill) it is in the namespace.
  const entry = () => map({ path: str(marker), ordinal: ints([1]) });
  const skillText = (other: Attributes, layers = 1) =>
    jsonLayers({ files_read: { path: marker, ordinal: [1] }, ...other }, layers);
  const fiText = (other: Attributes) => JSON.stringify({ skill: { files_read: { path: marker, ordinal: [1] } }, ...other });
  const namingList = () => list(map({ files_read: entry() }), map({ note: str(kept) }));
  // eval_attributes inside eval_attributes is an attribute map of its own, at any depth.
  const nestedEval = (depth: number): OtlpJsonValue => map({ [ORDINAL]: ints(ords), [PATH]: str(marker),
    ...(depth > 1 ? { eval_attributes: nestedEval(depth - 1) } : { innermost: str(kept) }) });
  const nestedEvalKept = (depth: number): Attributes => ({ [ORDINAL]: ords,
    ...(depth > 1 ? { eval_attributes: nestedEvalKept(depth - 1) } : { innermost: kept }) });

  const fiMap = { skill: { load: kept }, trace: kept };
  const evalMap = { [ORDINAL]: ords, [UNMANAGED]: MAX_COUNT, [DROPPED]: 0, fi: { load: kept },
    'fi.skill': goJson({ layer: kept }), eval_attributes: nestedEvalKept(3), normal: kept };
  const eventKept = {
    fi: { skill: { load: kept } },
    'fi.skill': goJson({ event: kept }),
    normal: kept,
    [EVENT_KEPT]: kept,
  };
  const evalText = { fi: { load: kept }, [DROPPED]: MAX_COUNT, [ORDINAL]: ords, [UNMANAGED]: MAX_COUNT, normal: kept };
  const twoLayers = { [ORDINAL]: ords, normal: kept };
  const atDepth = `${kept} ${escapedChar('0041', MAX_UNESCAPES)}`;
  const atLength = escapedText(MAX_ESCAPED_LENGTH);

  const limit: Case[] = [{
    // Maps, and an event: 32 ordinals up to 999999 and counts up to MaxInt32 stay at an eval_attributes
    // root; nested entries under fi, fi.skill and eval_attributes three deep go. The event keeps its
    // non-evidence attributes and cleaned fi / fi.skill containers while dropping file-read evidence.
    name: 'file-evidence.maps-at-limit',
    attributes: {
      [ORDINAL]: ints(ords), [UNMANAGED]: int(MAX_COUNT), [DROPPED]: int(0), [PATH]: str(marker),
      fi: map({ skill: map({ files_read: entry(), load: str(kept) }), trace: str(kept) }),
      'fi.skill': str(skillText({ note: kept })),
      eval_attributes: map({
        [ORDINAL]: ints(ords), [UNMANAGED]: int(MAX_COUNT), [DROPPED]: int(0), [PATH]: str(marker),
        fi: map({ skill: map({ files_read: entry() }), load: str(kept) }),
        'fi.skill': str(skillText({ layer: kept }, TEXT_LAYERS)),
        eval_attributes: nestedEval(3),
        normal: str(kept),
      }),
    },
    events: [{ name: 'file-evidence.read', timeUnixNano: at, attributes: pairs({
      fi: map({ skill: map({ files_read: entry(), load: str(kept) }) }),
      'fi.skill': str(skillText({ event: kept })), [PATH]: str(marker), normal: str(kept),
      [EVENT_KEPT]: str(kept),
    }) }],
    stored: {
      string: { 'fi.skill': goJson({ note: kept }) },
      number: { [UNMANAGED]: MAX_COUNT, [DROPPED]: 0 },
      extra: { [ORDINAL]: ords, fi: fiMap, eval_attributes: evalMap },
      events: [eventKept],
    },
    read: {
      attributes: { [ORDINAL]: ords, [UNMANAGED]: MAX_COUNT, [DROPPED]: 0, fi: fiMap,
        'fi.skill': goJson({ note: kept }), eval_attributes: evalMap },
      events: [eventKept],
    },
  }, {
    // eval_attributes as one layer of JSON text: its root keeps the bounds and is written again
    // key-sorted; a list naming the namespace inside it, and an ordinal nested under fi, go.
    name: 'file-evidence.text-at-limit',
    attributes: {
      eval_attributes: str(JSON.stringify({
        [ORDINAL]: ords, [UNMANAGED]: MAX_COUNT, [DROPPED]: MAX_COUNT, [PATH]: marker,
        fi: { skill: { files_read: { path: marker, ordinal: [1] } }, load: kept },
        'fi.skill': [{ files_read: { path: marker } }, { note: kept }],
        normal: kept,
      })),
      fi: str(JSON.stringify({ skill: { files_read: { ordinal: [1] } }, other: kept })),
    },
    stored: { ...nothing.stored, string: { eval_attributes: goJson(evalText), fi: goJson({ other: kept }) } },
    read: { attributes: { eval_attributes: evalText, fi: goJson({ other: kept }) }, events: [] },
  }, {
    // Two layers of JSON text, the most the collector reads: read through, cleaned, stored as one layer.
    name: 'file-evidence.two-layers',
    attributes: {
      eval_attributes: str(jsonLayers({ [ORDINAL]: ords, [PATH]: marker, normal: kept }, TEXT_LAYERS)),
      'fi.skill': str(skillText({ layer: kept }, TEXT_LAYERS)),
    },
    stored: { ...nothing.stored, string: { eval_attributes: goJson(twoLayers), 'fi.skill': goJson({ layer: kept }) } },
    read: { attributes: { eval_attributes: twoLayers, 'fi.skill': goJson({ layer: kept }) }, events: [] },
  }, {
    // Escapes 16 layers deep resolve: text naming nothing is kept as sent, text naming the
    // namespace only once resolved is dropped. The read shows text that is no object as {}.
    name: 'file-evidence.escapes-at-limit',
    attributes: {
      eval_attributes: str(atDepth),
      'fi.skill': str(`files${escapedChar('005f', MAX_UNESCAPES)}read ${marker}`),
      fi: str(fiText({ escapes: kept })),
    },
    stored: { ...nothing.stored, string: { eval_attributes: shown(atDepth), fi: goJson({ escapes: kept }) } },
    read: { attributes: { eval_attributes: {}, fi: goJson({ escapes: kept }) }, events: [] },
  }, {
    // Text with an escape is resolved up to 1 MiB long: at exactly that length it names nothing and is kept.
    name: 'file-evidence.length-at-limit',
    attributes: { eval_attributes: str(atLength), 'fi.skill': str(skillText({ size: kept })) },
    stored: { ...nothing.stored, string: { eval_attributes: shown(atLength), 'fi.skill': goJson({ size: kept }) } },
    read: { attributes: { eval_attributes: {}, 'fi.skill': goJson({ size: kept }) }, events: [] },
  }];

  const past: Case[] = [{
    // 33 ordinals, ordinal 1000000, count MaxInt32 + 1 and -1 go, on the span and at an
    // eval_attributes root; a list under fi.skill naming the namespace goes whole.
    name: 'file-evidence.maps-one-past',
    attributes: {
      [ORDINAL]: ints(ordinals(MAX_ENTRIES + 1)), [UNMANAGED]: int(MAX_COUNT + 1), [DROPPED]: int(-1),
      'fi.skill': namingList(),
      eval_attributes: map({
        [ORDINAL]: ints(ordinals(MAX_ENTRIES + 1)), [UNMANAGED]: int(MAX_COUNT + 1), [DROPPED]: int(-1),
        eval_attributes: map({ [ORDINAL]: ints(ordinals(MAX_ENTRIES, MAX_ORDINAL + 1)), normal: str(kept) }),
        'fi.skill': namingList(),
        normal: str(kept),
      }),
    },
    stored: { ...nothing.stored, extra: { eval_attributes: { eval_attributes: { normal: kept }, normal: kept } } },
    read: { attributes: { eval_attributes: { eval_attributes: { normal: kept }, normal: kept } }, events: [] },
  }, {
    // Three layers of JSON text no longer read as an object, so holder text naming the namespace goes.
    name: 'file-evidence.three-layers',
    attributes: {
      eval_attributes: str(jsonLayers({ [ORDINAL]: ords, [PATH]: marker, normal: kept }, TEXT_LAYERS + 1)),
      'fi.skill': str(skillText({ layer: kept }, TEXT_LAYERS + 1)),
    },
    ...nothing,
  }, {
    // Escapes still left after 16 layers count as naming the namespace, even where they name nothing.
    name: 'file-evidence.escapes-one-past',
    attributes: {
      eval_attributes: str(`${kept} ${escapedChar('0041', MAX_UNESCAPES + 1)}`),
      'fi.skill': str(`files${escapedChar('005f', MAX_UNESCAPES + 1)}read ${marker}`),
    },
    ...nothing,
  }, {
    // Text with an escape one character past 1 MiB is not resolved and counts as naming the namespace.
    name: 'file-evidence.length-one-past',
    attributes: { eval_attributes: str(escapedText(MAX_ESCAPED_LENGTH + 1)) },
    ...nothing,
  }];

  return {
    // Resource attributes are checked for fi.skill too, as text and as a map.
    limit: { resource: { 'fi.skill': str(skillText({ resource: kept })) }, members: limit },
    past: { resource: { 'fi.skill': map({ files_read: entry(), resource: str(kept) }) }, members: past },
  };
}

function otlpExport(projectName: string, traceHex: string, resource: Values,
  members: (Case & { spanId: string })[], start: bigint): OtlpExport {
  const root = members[0];
  return {
    resourceSpans: [{
      resource: { attributes: pairs({ ...resource, project_name: str(projectName), 'service.name': str(projectName) }) },
      scopeSpans: [{
        scope: { name: 'e2e-harness' },
        spans: members.map((member): OtlpSpan => ({
          traceId: traceHex, spanId: member.spanId,
          ...(member === root ? {} : { parentSpanId: root.spanId }),
          name: member.name, kind: 1,
          startTimeUnixNano: String(start), endTimeUnixNano: String(start + 50_000_000n),
          attributes: pairs(member.attributes), status: { code: 1 },
          ...(member.events ? { events: member.events } : {}),
        })),
      }],
    }],
  };
}

test('SKILLS-E2E-157: nested skill file-read evidence keeps only bounded ordinals and counts', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-157', area: 'skills',
    userGoal: 'Send agent telemetry whose attribute values nest skill file-read evidence, and read back only its bounded ordinals and counts',
    steps: [
      'sign in as the organization owner provisioned for this Playwright worker (shared by its flows) with its OTLP API key pair',
      'send two OTLP/JSON exports at once to the collector: one trace whose span, event, resource and eval attributes nest file-read entries in maps, lists and JSON text at each limit the collector reads to, and one trace one past each limit',
      'read both traces from the trace detail the Observe drawer opens',
      'read every span, with its eval attributes, from the span detail the drawer opens',
    ],
    backendChecks: [
      'stored spans: fi, fi.skill and eval_attributes (and eval_attributes inside it, three deep) keep every other value and lose each nested file-read entry, in maps and in JSON text read through two layers; resource fi.skill is stored without the nested file-read entry; a span event keeps its non-evidence attributes and cleaned fi / fi.skill containers without file-read entries',
      'stored spans:an eval_attributes root keeps 32 ordinals up to 999999 and counts up to 2147483647; 33 ordinals, ordinal 1000000, counts 2147483648 and -1, holder text three JSON layers deep and holder lists naming the namespace are dropped',
      'stored spans:holder text whose escapes resolve within 16 layers, or that is 1 MiB long, is stored as sent; 17 layers, or 1 MiB plus one character, is dropped',
      'the reported-text marker is in no stored spans row and no detail response, while the kept text beside it is in both',
      'the trace detail and the span detail return the same bounded attributes and events for each of the nine spans',
    ],
  }),
}, async ({ actor, request, probe }, testInfo) => {
  // Worst case: two concurrent deliveries (30 s budget each) 30 s + two SPAN_VISIBLE polls 2 x 15 s
  // + the two trace details at once 9.5 s + nine span details one at a time 9 x 9.5 s = 155 s, each
  // read at its full read deadline (TRACE_DETAIL_DEADLINE_MS, trace_detail_reads.py); 240 s leaves
  // 85 s for the TrajectDB and PG probe reads and margin.
  test.setTimeout(240_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  // Minted from [a-z0-9-], so a substring search finds them through every JSON encoding.
  const marker = `e2e-reported-text-${suffix}`; // stands for text a skill file read reported
  const kept = `e2e-kept-text-${suffix}`; // ordinary text beside it, which every read keeps
  const resourceSkill = { 'fi.skill': goJson({ resource: kept }) }; // both resources' fi.skill, as stored
  // The actor is worker-scoped (lib/fixtures.ts), so its organization is shared with the other flows
  // on this worker: this unique project name, with the random trace ids, is what isolates the flow.
  const projectName = `e2e-skills157-${suffix}`;
  const start = BigInt(Date.now()) * 1_000_000n;
  const built = cases(marker, kept, String(start));
  const seeded = [built.limit, built.past].map(trace => ({
    traceHex: randomBytes(16).toString('hex'),
    resource: trace.resource,
    members: trace.members.map(member => ({ ...member, spanId: randomBytes(8).toString('hex') })),
  }));
  const all = seeded.flatMap(trace => trace.members);
  const spanIds = all.map(member => member.spanId).sort();

  const receipts = await test.step('send both exports at once to the collector with the org API key', () => {
    const cfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey };
    return Promise.all(seeded.map(trace => sendOtlpExport(request, cfg,
      otlpExport(projectName, trace.traceHex, trace.resource, trace.members, start))));
  });
  // The receipt carries the dashed trace id the collector stores.
  const traceIds = receipts.map(receipt => receipt.spans[0].traceId);
  const params = { a: traceIds[0], b: traceIds[1] };
  await testInfo.attach('seeded-file-evidence', {
    body: JSON.stringify({ projectName, traceIds, spans: Object.fromEntries(all.map(m => [m.name, m.spanId])) }),
    contentType: 'application/json',
  });

  await test.step('storage: each span row holds only bounded file-read evidence', async () => {
    let rows: StoredRow[] = [];
    await expect.poll(async () => {
      rows = await probe.tdb<StoredRow>(SPANS, params);
      return rows.map(row => row.id).sort();
    }, POLL.SPAN_VISIBLE).toEqual(spanIds);
    const byId = new Map(rows.map(row => [row.id, row]));
    for (const member of all) expect(storedHolders(byId.get(member.spanId)!), member.name).toEqual(member.stored);
    // resource_attrs keeps each name as sent (beside the stamped fi.org_id).
    expect(rows.map(row => [row.id, (JSON.parse(row.resource) as Attributes)['fi.skill']]))
      .toEqual(rows.map(row => [row.id, resourceSkill['fi.skill']]));
    const raw = JSON.stringify(await probe.tdb('SELECT * FROM spans FINAL WHERE trace_id IN ({a:String}, {b:String})', params));
    expect({ kept: raw.includes(kept), reported: raw.includes(marker) }).toEqual({ kept: true, reported: false });
  });

  await test.step('API: the trace and span details return the same bounded evidence', async () => {
    // The detail reads find the trace through its curated row, a separate best-effort insert.
    await expect.poll(async () => (await probe.tdb<{ id: string }>(
      'SELECT trace_id AS id FROM curated_traces FINAL WHERE trace_id IN ({a:String}, {b:String})', params)).length, POLL.SPAN_VISIBLE).toBe(2);
    const projects = await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2', [projectName, actor.organizationId]);
    expect(projects).toHaveLength(1);
    const query = { project_id: projects[0].id };
    const traces = await Promise.all(traceIds.map(id =>
      actor.api.get<{ result: { observation_spans: DetailEntry[] } }>(TRACE_DETAIL(id), query)));
    const traced = new Map(traces.flatMap(trace => walk(trace.result.observation_spans)).map(span => [span.id, span]));
    expect([...traced.keys()].sort()).toEqual(spanIds);
    for (const member of all) {
      expect(readHolders(traced.get(member.spanId)!, resourceSkill), `${member.name} in the trace detail`).toEqual(member.read);
    }
    // One span detail at a time: each re-reads its whole trace (the limit trace holds a 1 MiB row)
    // under the 9.5 s trace-detail read deadline, and the client does not retry a 503.
    type SpanDetail = { result: { observation_span: DetailSpan } };
    const spans: SpanDetail[] = [];
    for (const member of all) spans.push(await actor.api.get<SpanDetail>(SPAN_DETAIL(member.spanId), query));
    for (const [index, member] of all.entries()) {
      expect(readHolders(spans[index].result.observation_span, resourceSkill), `${member.name} in the span detail`).toEqual(member.read);
    }
    const text = JSON.stringify([traces, spans]);
    expect({ kept: text.includes(kept), reported: text.includes(marker) }).toEqual({ kept: true, reported: false });
  });
});
