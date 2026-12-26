import { describe, expect, it } from "vitest";
import {
  TracerTopicsSessionsListResponse,
  TracerTopicsTranscriptListResponse,
} from "src/generated/api-contracts/api.zod";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import { sessionsParams } from "../../explore/api/topicSessionsApi";
import { answer, found, refund, said } from "./conversations";

const transcript = (result) =>
  TracerTopicsTranscriptListResponse.parse({ status: true, result }).result;
const sessions = (result) =>
  TracerTopicsSessionsListResponse.parse({ status: true, result }).result;

const NOTHING_MEASURED = {
  turns: null,
  duration_ms: null,
  tokens: null,
  cost_usd: null,
  error_count: null,
};

// A request with a parameter the contract does not know is refused in the
// browser, before it is sent: the list then stays empty with no error of the
// server's to see.
describe("what the reader's list asks for", () => {
  const PROJECT = "8f3a51c2-0000-4000-8000-0000000000aa";
  const checked = (params) =>
    validateContractedRequestConfig({
      method: "get",
      url: "/tracer/topics/8f3a51c2-0000-4000-8000-0000000000bb/sessions/",
      params,
    });

  it.each([
    ["every id", { kind: "ids", limit: 5000 }],
    ["the ids of those that ended badly", { kind: "ids", ended_badly: true }],
    ["the first page", { kind: "all", page_size: 20, offset: 0 }],
    [
      "a later page with its words",
      { kind: "all", page_size: 20, offset: 40, words: true },
    ],
  ])("is known to the contract: %s", (_, options) => {
    const range = {
      start: "2026-12-01T00:00:00Z",
      end: "2026-12-08T00:00:00Z",
    };
    const result = checked(sessionsParams(PROJECT, { ...range, ...options }));
    expect(result).toMatchObject({ ok: true });
    expect(result.skipped).toBeUndefined();
  });

  it("would be refused for a parameter that is not", () => {
    const params = { ...sessionsParams(PROJECT, { kind: "all" }), wrods: true };
    expect(checked(params).ok).toBe(false);
  });
});

describe("the generated check of a conversation", () => {
  it("keeps every field the reader is made from", () => {
    const sent = refund({
      diagnosis: found({
        quotes: [{ text: "Your refund is done.", turn: 1, broke: true }],
        evals: [{ name: "Tone", passed: true, score: null, label: "" }],
      }),
    });
    const kept = transcript(sent);
    expect(kept.diagnosis).toEqual(sent.diagnosis);
    expect(kept.exchanges).toEqual(sent.exchanges);
    expect(kept.turns).toEqual(sent.turns);
  });

  it("takes null wherever something is not known", () => {
    const diagnosis = found({
      broke_turn: null,
      read_at: null,
      quotes: [{ text: "It is done", turn: null, broke: null }],
      metrics: NOTHING_MEASURED,
      evals: [{ name: "Tone", passed: null, score: null, label: "" }],
    });
    const sent = answer([said(1, "user", "Hi")], {
      started_at: null,
      topic: null,
      links: { session_url: null, trace_url: null },
      diagnosis,
      exchanges: [
        {
          turn: 1,
          started_at: null,
          latency_ms: null,
          trace_id: "",
          trace_url: null,
        },
      ],
    });
    expect(transcript(sent).diagnosis).toEqual(diagnosis);
    expect(transcript({ ...sent, diagnosis: null }).diagnosis).toBeNull();
  });

  it("takes an answer from before these fields, and one whose text is gone", () => {
    const { diagnosis: _d, exchanges: _e, ...before } = refund();
    expect(transcript(before).turns).toHaveLength(5);
    const gone = answer([], {
      text_missing: true,
      reading: { asked: "", did: "", quotes: ["It is done"] },
    });
    expect(transcript(gone).reading.quotes).toEqual(["It is done"]);
  });

  it("takes a row with its diagnosis, and one that has none", () => {
    const row = {
      unit_id: "u1",
      started_at: null,
      outcome: "unclear",
      user_id: "",
      chips: [],
      ask: "",
      broke_reply: "",
      broke_turn: null,
      summary: "",
      moved_out: false,
      diagnosis: null,
    };
    const list = { total: 2, next_cursor: null, daily: null };
    const rows = [row, { ...row, unit_id: "u2", diagnosis: found() }];
    expect(sessions({ ...list, rows }).rows).toEqual(rows);
  });
});
