import { useEffect, useMemo } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  errorStatus,
  readingQuery,
  tracesQuery,
} from "src/sections/topics/explore/api/topicSessionsApi";
import { DEFAULT_LENS } from "src/sections/topics/explore/observe/observeTopicColumn";
import { useTopicsReadable } from "src/sections/topics/explore/observe/useTopicsReadable";
import { preloadReading } from "./ReadingPlace";

// The AI's reading of the session that is open, for those who may see Topics.
// It is asked for after the words, or beside them where it is known that there
// is one, never before them, and it is nobody's fault
// when there is none: Topics switched off, not in the plan, not live here, the
// session not read, read without a model, deleted, or the request failed. All
// of these are "no reading", and nothing is said of any of them.

const MODEL_READ = (diagnosis) => Boolean(diagnosis?.by_model);

const LANGS = { arabic: "ar", chinese: "zh", japanese: "ja", korean: "ko" };
/** The language of the conversation where its letters need to be told, by what
 * the reading noted of it. */
export const langOf = (reading) =>
  LANGS[
    String(
      reading?.chips?.find((chip) => chip?.key === "language")?.value ?? "",
    ).toLowerCase()
  ];

/** The turns an answer of the transcript endpoint names, by their trace. */
export const namedOf = (exchanges) =>
  (exchanges ?? [])
    .filter((one) => one.trace_id)
    .map((one) => ({
      turn: one.turn,
      traceId: one.trace_id,
      startedAt: one.started_at ?? null,
      traceUrl: one.trace_url ?? null,
    }));

/** Whether what a reading laid over the words (`over`, a ReadingOver) is of
 * these turns: one that came before the words was laid over none of them. */
export const isLaid = (over, exchanges) =>
  Boolean(over) && over.lookedIn === exchanges.length;

/** Whether it is known by now where it broke, or that nobody knows. The row of
 * a topic's list may not tell: then its answer, while that is `waiting`, may. */
export const knowsBreak = ({ exchanges, over, waiting }) =>
  isLaid(over, exchanges) && (!over.failed || over.broke !== null || !waiting);

/** The trace of the turn that broke, by the reading's answer: also where that
 * turn is not loaded yet. Null where it broke nowhere, or nobody knows. */
export function brokeTraceOf(reading) {
  const { failure_present: failed, broke_turn: broke } =
    reading?.diagnosis ?? {};
  if (!failed) return null;
  return reading.named.find((one) => one.turn === broke)?.traceId ?? null;
}

/**
 * The place of the turn that broke, where a session begins that was opened
 * from its topic; null for its beginning. While what draws the reading is on
 * its way its answer alone says which trace broke; of a recorded call, which
 * is one trace of many turns, that is not enough.
 */
export function breakOf({ exchanges, reading, over = null }) {
  if (isLaid(over, exchanges) && over.broke) return over.broke.index;
  const trace = brokeTraceOf(reading);
  const turns = exchanges.filter((one) => one.traceId === trace);
  return turns.length === 1 ? turns[0].index : null;
}

// How much of the messages the AI was given; null in an answer without words.
const givenOf = (turns) =>
  turns.length
    ? {
        of: turns.length,
        left: turns.filter((one) => one.read === "none").length,
        part: turns.filter((one) => one.read === "part").length,
      }
    : null;

/** An answer of the transcript endpoint, with or without words, as a Reading
 * (screenTypes); null where no model read the conversation. */
export function readingOf(answer, lens = DEFAULT_LENS) {
  if (!MODEL_READ(answer?.diagnosis)) return null;
  return {
    unitId: String(answer.unit_id),
    lens,
    outcome: answer.outcome,
    diagnosis: answer.diagnosis,
    topic: answer.topic ?? null,
    chips: answer.chips ?? [],
    named: namedOf(answer.exchanges),
    verdicts: answer.verdicts ?? [],
    textMissing: Boolean(answer.text_missing),
    given: givenOf(answer.turns ?? []),
  };
}

/** The same from a row of a topic's list or a card, which knows all but the
 * traces: it stands from the first paint. */
export function readingOfRow(row, topic, lens = DEFAULT_LENS) {
  if (!MODEL_READ(row?.diagnosis)) return null;
  const { verdict } = row.diagnosis;
  return {
    unitId: String(row.unit_id),
    lens,
    outcome: row.outcome,
    diagnosis: row.diagnosis,
    topic: topic?.id ? { id: topic.id, name: topic.name, lens } : null,
    chips: row.chips ?? [],
    named: [],
    verdicts: verdict ? [verdict] : [],
    textMissing: false,
    partial: true,
  };
}

/**
 * `{reading, waiting, at, may}` for the session `id`: `at` is when the answer
 * came, `may` that this person reads Topics of the project.
 * `after`: the first words are on the screen. `topic` ({id, name, lens}) is the
 * topic it was opened from, and `known` its row there; `awaits`: the opener
 * knows that it was read, and no more. Then the reading is asked for at once.
 * `wanted`: false once this person switched the reading off.
 */
export default function useSessionReading({
  projectId,
  id,
  lens,
  after = false,
  known = null,
  topic = null,
  awaits = false,
  wanted = true,
}) {
  const client = useQueryClient();
  const from = lens || topic?.lens || DEFAULT_LENS;
  const asked = readingQuery(projectId, id, from);
  // One that was read before, or ahead, waits for no words either: it stands
  // there from the first paint, and moves nothing.
  const isHere = Boolean(id && client.getQueryData(asked.queryKey));
  const asks = Boolean(id && (after || known || topic?.id || awaits || isHere));
  // Whether there may be one is looked up beside the words, so that it need not
  // be afterwards, and also where it is switched off: only then can it be
  // switched on again.
  const { readable, asking, unit } = useTopicsReadable(projectId, {
    enabled: Boolean(id),
  });
  const isLive = readable && unit === "sessions";
  const may = asks && isLive;
  const enabled = wanted && may;
  // What draws it is loaded meanwhile.
  const isLikely = Boolean(id) && wanted && isLive;
  useEffect(() => {
    if (isLikely) preloadReading();
  }, [isLikely]);
  const query = useQuery({ ...asked, enabled });
  // Known once somebody named another turn: then every trace has its number.
  const { data: every } = useQuery({
    ...tracesQuery(projectId, id),
    enabled: false,
  });
  const row = known && String(known.unit_id) === String(id) ? known : null;
  const first = useMemo(
    () => (wanted ? readingOfRow(row, topic, from) : null),
    // The topic is a new object with every drawing of the opener.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [wanted, row, topic?.id, topic?.name, from],
  );
  const read = useMemo(() => {
    const found = enabled ? readingOf(query.data, from) : null;
    if (!found || !every?.length) return found;
    // The kept list may be older than the reading, whose own turns come first.
    const own = new Set(found.named.map(({ turn }) => turn));
    const others = namedOf(every).filter(({ turn }) => !own.has(turn));
    return { ...found, named: [...found.named, ...others] };
  }, [enabled, query.data, from, every]);
  // Deleted a moment ago: its row may still be on the screen behind.
  const gone = query.isError && errorStatus(query.error) === 404;
  // The answer counts also where it says that there is none any more.
  const answered = enabled && query.isSuccess;
  return {
    reading: gone || answered ? read : first,
    may,
    // Whether there may be one is asked before it is.
    waiting: wanted && ((asks && asking) || (enabled && query.isLoading)),
    at: query.dataUpdatedAt || 0,
  };
}

/** Asks for the reading of the session `id` ahead, once `enabled`, so that it
 * is there when somebody goes on to it. */
export function useReadingAhead({ projectId, id, lens, enabled }) {
  const client = useQueryClient();
  useEffect(() => {
    if (!enabled || !projectId || !id) return;
    client.prefetchQuery(readingQuery(projectId, id, lens || DEFAULT_LENS));
  }, [client, enabled, projectId, id, lens]);
}
