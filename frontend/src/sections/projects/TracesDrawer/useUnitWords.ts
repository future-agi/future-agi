import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import type {
  TopicTranscriptApi,
  TopicTranscriptTurnApi,
} from "src/generated/api-contracts/api.schemas";
import {
  errorStatus,
  transcriptQuery,
} from "src/sections/topics/explore/api/topicSessionsApi";
import type {
  Exchange,
  Message,
  Reading,
  SessionReading,
  SessionWords,
  Stretch,
  ToolCall,
} from "./screenTypes";
import { readingOf } from "./useSessionReading";

// The words of a conversation that is no session: a run or a call, one trace
// of a project whose topics count those. There is no session to query: its
// words and its reading come in one answer of the transcript endpoint, whole.
// This is the only place where that endpoint's text is shown.

const RUN = /^(turn|agent|chain|conversation)$/;

function callOf(tool: NonNullable<TopicTranscriptTurnApi["tool"]>): ToolCall {
  const kind = tool.kind === "step" ? "step" : "tool";
  const step = tool.step_kind || "";
  return {
    // A step of the agent is named with its kind; the run itself by it alone.
    name:
      kind === "step" && RUN.test(step)
        ? step
        : `${tool.name}${kind === "step" && step ? ` (${step})` : ""}`,
    kind,
    failed: tool.status === "error",
    input: tool.input ?? "",
    result: tool.result ?? "",
    error: tool.error ?? "",
  };
}

const messageOf = (turn: TopicTranscriptTurnApi): Message => ({
  role: turn.role,
  text: String(turn.text ?? ""),
  ...(turn.tool ? { tool: callOf(turn.tool) } : null),
  cut: turn.cut ?? null,
});

/** A turn of a run or a call. `omittedBefore`: how many messages of the call, or
 * turns, were left out for their size right before it. */
export type UnitExchange = Exchange & { omittedBefore: number };

// A turn while the messages are read. `unlisted`: the answer holds not all of
// its tool calls.
interface Group {
  turn: number;
  messages: Message[];
  unlisted: boolean;
  omittedBefore: number;
}

/**
 * The turns of an answer. A recorded call is one trace of many turns: each
 * time the caller speaks again a new one begins, and those are counted here.
 * Else a turn's place is the one it has in the conversation, also where turns
 * before it were left out.
 */
export function exchangesOf(answer: TopicTranscriptApi): UnitExchange[] {
  const facts = new Map(
    (answer.exchanges ?? []).map((one) => [one.turn, one] as const),
  );
  const groups: Group[] = [];
  answer.turns.forEach((one) => {
    const turn = one.turn ?? 1;
    const last = groups.at(-1);
    const gap = one.omitted_before ?? 0;
    const again =
      one.role === "user" &&
      last?.messages.some((message) => message.role === "agent");
    const begins = !last || last.turn !== turn || again || gap > 0;
    const group: Group = begins
      ? { turn, messages: [], unlisted: false, omittedBefore: gap }
      : last;
    if (begins) groups.push(group);
    // Of a call, one trace, the mark of steps left out stands on the next
    // words of the agent, which may be those of the next turn; and of the
    // messages left out nobody knows whose turn they were of.
    const opens = group.messages.every((message) => message.role === "user");
    const before = groups.at(-2);
    if (one.steps_unlisted || (gap > 0 && before?.turn === turn)) {
      group.unlisted = true;
      if (before?.turn === turn && opens) before.unlisted = true;
    }
    group.messages.push(messageOf(one));
  });
  const split = groups.some(
    (one, k) => k > 0 && one.turn === groups[k - 1].turn,
  );
  const metrics = answer.diagnosis?.metrics;
  const lone = groups.length === 1;
  return groups.map(({ turn, messages, unlisted, omittedBefore }, k) => {
    const known = facts.get(turn);
    const first = groups[k - 1]?.turn !== turn;
    // How long the whole call took is not how long one turn of it did.
    const shared = groups[k + 1]?.turn === turn || !first;
    const tools = messages.flatMap((one) =>
      one.tool?.kind === "tool" ? [one.tool] : [],
    );
    const failed = tools.filter((one) => one.failed);
    return {
      traceId: known?.trace_id || answer.unit_id,
      index: split ? k : turn - 1,
      startedAt: first ? known?.started_at ?? null : null,
      latencyMs: shared ? null : known?.latency_ms ?? null,
      cost: lone ? metrics?.cost_usd ?? null : null,
      tokens: lone ? metrics?.tokens ?? null : null,
      userId: null,
      evals: [],
      unavailable: [],
      // Of a list that is not whole neither number is known.
      toolCount: unlisted ? null : tools.length,
      failedToolCount: unlisted ? null : failed.length,
      failedTools: [...new Set(failed.map((one) => one.name))].slice(0, 3),
      failure: null,
      messages,
      omittedBefore,
    };
  });
}

/** What is there, as stretches without a gap. */
export function stretchesOf(exchanges: Exchange[]): Stretch[] {
  const out: [number, number][] = [];
  exchanges.forEach(({ index }) => {
    const last = out.at(-1);
    if (last && index === last[1] + 1) last[1] = index;
    else out.push([index, index]);
  });
  return out;
}

const NOTHING = () => {};
const NONE = { state: "none", prevId: null, nextId: null } as const;

/** Of a run or a call: its words, in the shape a session's have, and its
 * reading. */
export default function useUnitWords(
  id: string | null,
  {
    projectId,
    lens,
    userId = null,
    enabled = true,
  }: {
    projectId: string;
    lens?: string;
    userId?: string | null;
    enabled?: boolean;
  },
): { words: SessionWords; reading: SessionReading & { at: number } } {
  const query = useQuery({
    ...transcriptQuery(projectId, id, lens),
    enabled: Boolean(enabled && projectId && id),
  });
  const { refetch } = query;
  const answer = (query.data ?? null) as
    | (TopicTranscriptApi & { content_unavailable?: boolean | null })
    | null;
  const exchanges = useMemo(
    () => (answer ? exchangesOf(answer) : []),
    [answer],
  );
  const words = useMemo((): SessionWords => {
    let status: SessionWords["status"] = "waiting";
    if (answer) status = "ready";
    // A conversation nothing is stored of any more is a 404.
    else if (query.isError) {
      status = errorStatus(query.error) === 404 ? "missing" : "failed";
    }
    let gone: SessionWords["gone"] = null;
    if (answer?.content_unavailable) gone = "unreadable";
    else if (answer && !exchanges.length) gone = "deleted";
    const metrics = answer?.diagnosis?.metrics;
    // One trace lasted as long as it says itself, which is also what stands
    // over its turn: a reading keeps its own number, of the time it was read.
    const traces = answer?.exchanges ?? [];
    const durationMs =
      (traces.length === 1 ? traces[0].latency_ms : null) ??
      metrics?.duration_ms ??
      null;
    const last = (exchanges.at(-1)?.index ?? -1) + 1;
    const split = exchanges.some(
      (one, k) => k > 0 && one.traceId === exchanges[k - 1].traceId,
    );
    // The turns of a recorded call are counted here, not by the server. Else a
    // turn is a trace, and the answer names them all: `metrics.turns` counts
    // the roots, of which a trace may have several.
    const counted = split
      ? last
      : Math.max(last, answer?.exchanges?.length ?? 0);
    return {
      status,
      gone,
      exchanges,
      loaded: stretchesOf(exchanges),
      total: answer ? counted : null,
      facts: answer
        ? {
            startedAt: answer.started_at,
            durationMs,
            traces: null,
            cost: metrics?.cost_usd ?? null,
            tokens: metrics?.tokens ?? null,
            userId: userId || null,
          }
        : null,
      coverage: null,
      neighbours: NONE,
      pageFailed: false,
      loadingMore: false,
      loadingAll: false,
      // It came whole.
      full: true,
      loadNext: NOTHING,
      loadAt: async () => {},
      loadAll: NOTHING,
      retry: () => {
        refetch();
      },
    };
  }, [answer, exchanges, userId, query.isError, query.error, refetch]);
  const reading = useMemo(
    () => readingOf(answer, lens) as Reading | null,
    [answer, lens],
  );
  return {
    words,
    reading: {
      reading,
      waiting: query.isPending && query.fetchStatus !== "idle",
      at: query.dataUpdatedAt,
    },
  };
}
