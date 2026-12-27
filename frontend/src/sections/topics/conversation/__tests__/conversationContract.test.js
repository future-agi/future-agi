import { describe, expect, it, vi } from "vitest";
import {
  TracerTopicsSessionsListResponse,
  TracerTopicsTranscriptListResponse,
  TracerTopicsVerdictsCreateResponse,
  TracerTopicsVerdictsListResponse,
} from "src/generated/api-contracts/api.zod";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: http }));

import {
  answer,
  found,
  refund,
  said,
} from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import {
  RIGHT,
  WRONG,
} from "src/sections/projects/TracesDrawer/reading/verdictModel";
import {
  fetchReading,
  sessionsParams,
} from "../../explore/api/topicSessionsApi";
import { saveVerdict } from "../../explore/api/verdictsApi";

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
    [
      "the ids of those that ended one way",
      { kind: "ids", outcome: "partial" },
    ],
    ["how many ended each way", { kind: "ids", limit: 1, outcomes: true }],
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

describe("what the session screen asks of a reading", () => {
  const asked = async (options) => {
    http.get.mockClear();
    http.get.mockResolvedValue({ data: { status: true, result: refund() } });
    await fetchReading(
      "8f3a51c2-0000-4000-8000-0000000000aa",
      "u1",
      "want",
      options,
    );
    const [[url, config]] = http.get.mock.calls;
    return validateContractedRequestConfig({ method: "get", url, ...config });
  };

  it("is known to the contract, with every trace or with those it names", async () => {
    expect(await asked()).toMatchObject({ ok: true });
    expect(await asked({ everyTrace: true })).toMatchObject({ ok: true });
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

describe("what people say of a reading", () => {
  const PROJECT = "8f3a51c2-0000-4000-8000-0000000000aa";
  const url = "/tracer/topics/verdicts/";
  const right = {
    verdict: "right",
    nothing_broke: false,
    turn: null,
    by: { id: "u1", name: "Asha" },
    mine: true,
    at: "2026-12-26T14:02:00.123456+00:00",
  };
  // Of somebody whose account is gone.
  const wrong = { ...right, verdict: "wrong", turn: 6, by: null, mine: false };

  it.each([
    ["right", RIGHT],
    ["wrong", WRONG],
    ["nothing broke", { ...WRONG, nothing_broke: true }],
    ["another turn", { ...WRONG, turn: 6 }],
    ["taken back", null],
  ])("is known to the contract when it is sent: %s", async (_, word) => {
    let sent = null;
    http.post.mockImplementationOnce((to, data) => {
      sent = { method: "post", url: to, data };
      return Promise.resolve({ data: { result: null } });
    });
    await saveVerdict({
      projectId: PROJECT,
      lens: "want",
      id: "s1",
      // As the server writes it.
      readAt: "2026-12-21T00:00:00.123456+00:00",
      word,
    });
    expect(sent.url).toBe(url);
    const result = validateContractedRequestConfig(sent);
    expect(result).toMatchObject({ ok: true });
    expect(result.skipped).toBeUndefined();
  });

  it("is known to the contract when it is asked for", () => {
    const params = { project_id: PROJECT, unit_id: "s1", lens: "want" };
    const checked = (extra) =>
      validateContractedRequestConfig({
        method: "get",
        url,
        params: { ...params, ...extra },
      });
    expect(checked()).toMatchObject({ ok: true });
    expect(checked().skipped).toBeUndefined();
    expect(checked({ read_at: "now" }).ok).toBe(false);
  });

  it("comes with every field, null where nothing is known", () => {
    const result = {
      unit_id: "s1",
      lens: "want",
      read_at: "2026-12-21T00:00:00+00:00",
      verdicts: [right, wrong],
    };
    const body = { status: true, result };
    expect(TracerTopicsVerdictsListResponse.parse(body)).toEqual(body);
    expect(TracerTopicsVerdictsCreateResponse.parse(body)).toEqual(body);
    const words = [right, wrong];
    expect(transcript(refund({ verdicts: words })).verdicts).toEqual(words);
  });

  it("stands on a row, and is counted with the ids", () => {
    const list = { total: 1, rows: [], next_cursor: null, daily: null };
    const row = (verdict) => ({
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
      diagnosis: found({ verdict }),
    });
    const rows = [row(null), row(right), row(wrong)];
    expect(sessions({ ...list, rows }).rows).toEqual(rows);
    const checked = { total: 9, right: 8 };
    expect(sessions({ ...list, ids: ["u1"], checked }).checked).toEqual(
      checked,
    );
    expect(sessions({ ...list, checked: null }).checked).toBeNull();
  });
});
