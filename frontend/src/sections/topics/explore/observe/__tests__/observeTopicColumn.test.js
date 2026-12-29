import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => http.post(...args) },
}));

import {
  LOOKUP_BATCH,
  TOPIC_COLUMN_ID,
  loadTopicsForUnits,
  pickTopicEntry,
  requestTopic,
  rereadTopics,
  resetTopicLookups,
  splitTopicVisibility,
  topicColumnEntry,
  topicUnitIdOf,
  useTopicLookupStore,
  withTopicOfList,
  withoutTopicColumn,
} from "../observeTopicColumn";

const REFUND = {
  lens: "want",
  topic_id: "8f3a51c2-0000-4000-8000-000000000001",
  name: "Refund status",
  status: "active",
  sorting: false,
};
const FRUSTRATED = {
  lens: "feel",
  topic_id: "8f3a51c2-0000-4000-8000-000000000002",
  name: "Frustrated",
  status: "active",
  sorting: false,
};
const OTHER = {
  lens: "want",
  topic_id: null,
  name: "Other",
  status: "active",
  sorting: false,
};

const answer = (topics) =>
  Promise.resolve({ data: { status: true, result: { topics } } });

beforeEach(() => {
  resetTopicLookups();
  http.post.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("which topic a row shows", () => {
  it("shows the filter's lens, else What users want, else any topic", () => {
    expect(pickTopicEntry([FRUSTRATED, REFUND], null)).toBe(REFUND);
    expect(pickTopicEntry([FRUSTRATED, REFUND], "feel")).toBe(FRUSTRATED);
    expect(pickTopicEntry([FRUSTRATED], null)).toBe(FRUSTRATED);
    expect(pickTopicEntry([OTHER], null)).toBe(OTHER);
    expect(pickTopicEntry([], null)).toBeNull();
    expect(pickTopicEntry(undefined, null)).toBeNull();
  });

  it("looks a row up by the unit Topics counts", () => {
    const session = { session_id: "s1" };
    const trace = { trace_id: "t1", trace_session_id: "s1" };
    expect(topicUnitIdOf(session, { list: "sessions", unit: "sessions" })).toBe(
      "s1",
    );
    // A trace on a project whose Topics counts sessions shows its session's.
    expect(topicUnitIdOf(trace, { list: "traces", unit: "sessions" })).toBe(
      "s1",
    );
    expect(topicUnitIdOf(trace, { list: "traces", unit: "traces" })).toBe("t1");
    expect(topicUnitIdOf(null, { list: "traces", unit: "traces" })).toBeNull();
  });

  // Trace's rows (list_traces_of_session) carry the customer's own name for
  // the session as an attribute. Topics knows the session by its id only.
  it("looks a Trace row's session up by its id, never by its name", () => {
    const id = "5b0e6a5e-6f0a-5c1e-9d0c-3a7b6f2f7e11";
    const row = {
      trace_id: "t1",
      trace_session_id: id,
      "session.id": "wc-90351b85c597",
      session_id: "crm-42",
    };
    const bySession = { list: "traces", unit: "sessions" };
    expect(topicUnitIdOf(row, bySession)).toBe(id);
    // A name that reads like an id is still a name.
    const named = "9f3b0c52-8a55-4a0e-8b1f-2f6f3f6f0a01";
    expect(topicUnitIdOf({ ...row, "session.id": named }, bySession)).toBe(id);
    // A trace in no session has no session's topic, whatever it is named.
    expect(
      topicUnitIdOf({ ...row, trace_session_id: null }, bySession),
    ).toBeNull();
    expect(topicUnitIdOf(row, { list: "traces", unit: "traces" })).toBe("t1");
  });
});

describe("the lookup", () => {
  it("reads a page's rows in one request and never asks twice", async () => {
    http.post.mockImplementation(() => answer({ s1: [REFUND], s2: [OTHER] }));
    await loadTopicsForUnits("p1", ["s1", "s2", "s3", "s1", ""]);
    expect(http.post).toHaveBeenCalledTimes(1);
    const [url, body] = http.post.mock.calls[0];
    expect(url).toContain("/tracer/topics/assignments/lookup/");
    expect(body).toEqual({ project_id: "p1", unit_ids: ["s1", "s2", "s3"] });
    const { entries } = useTopicLookupStore.getState();
    expect(entries["p1:s1"]).toEqual([REFUND]);
    // A row Topics has not read is known to have none.
    expect(entries["p1:s3"]).toEqual([]);
    await loadTopicsForUnits("p1", ["s1", "s2", "s3"]);
    expect(http.post).toHaveBeenCalledTimes(1);
  });

  it("splits more ids than one request takes", async () => {
    http.post.mockImplementation(() => answer({}));
    const ids = Array.from({ length: LOOKUP_BATCH + 3 }, (_, i) => `s${i}`);
    await loadTopicsForUnits("p1", ids);
    expect(http.post).toHaveBeenCalledTimes(2);
    expect(http.post.mock.calls[0][1].unit_ids).toHaveLength(LOOKUP_BATCH);
    expect(http.post.mock.calls[1][1].unit_ids).toHaveLength(3);
  });

  it("stops asking once Topics refuses the project", async () => {
    http.post.mockImplementation(() => Promise.reject({ statusCode: 409 }));
    await loadTopicsForUnits("p1", ["s1"]);
    expect(useTopicLookupStore.getState().unavailable.p1).toBe(true);
    await loadTopicsForUnits("p1", ["s2"]);
    expect(http.post).toHaveBeenCalledTimes(1);
  });

  it("asks again after a failure that may pass", async () => {
    http.post.mockImplementationOnce(() => Promise.reject({ statusCode: 503 }));
    await loadTopicsForUnits("p1", ["s1"]);
    expect(useTopicLookupStore.getState().unavailable.p1).toBeUndefined();
    // Its cell stops waiting: the row reads as not read.
    expect(useTopicLookupStore.getState().entries["p1:s1"]).toBeNull();
    http.post.mockImplementation(() => answer({ s1: [REFUND] }));
    await loadTopicsForUnits("p1", ["s1"]);
    expect(http.post).toHaveBeenCalledTimes(2);
    expect(useTopicLookupStore.getState().entries["p1:s1"]).toEqual([REFUND]);
  });

  it("is read again after a move for the rows it was asked for, which stay as they were until then", async () => {
    http.post.mockImplementation(() => answer({ s1: [REFUND, FRUSTRATED] }));
    await loadTopicsForUnits("p1", ["s1"]);
    let done;
    http.post.mockImplementation(
      () =>
        new Promise((resolve) => {
          done = () => resolve(answer({ s1: [OTHER, FRUSTRATED] }));
        }),
    );
    const read = rereadTopics("p1", ["s1", "s1", "never asked for"]);
    expect(http.post).toHaveBeenCalledTimes(2);
    expect(http.post.mock.calls[1][1].unit_ids).toEqual(["s1"]);
    const entries = () => useTopicLookupStore.getState().entries["p1:s1"];
    expect(entries()).toEqual([REFUND, FRUSTRATED]);
    done();
    await read;
    expect(entries()).toEqual([OTHER, FRUSTRATED]);
    await rereadTopics("p1", undefined);
    expect(http.post).toHaveBeenCalledTimes(2);
  });

  it("sends the cells' asks of one render together", async () => {
    vi.useFakeTimers();
    http.post.mockImplementation(() => answer({}));
    requestTopic("p1", "s1");
    requestTopic("p1", "s2");
    requestTopic("p1", "s1");
    expect(http.post).not.toHaveBeenCalled();
    await vi.runAllTimersAsync();
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(http.post.mock.calls[0][1].unit_ids).toEqual(["s1", "s2"]);
  });
});

describe("View columns", () => {
  it("lists the Topic column with where it comes from", () => {
    expect(topicColumnEntry(false)).toEqual({
      id: TOPIC_COLUMN_ID,
      name: "Topic",
      isVisible: false,
      tip: "New column from Insights › Topics",
    });
  });

  it("keeps the Topic choice apart from the project's columns", () => {
    expect(
      splitTopicVisibility({ [TOPIC_COLUMN_ID]: false, duration: true }),
    ).toEqual({ topic: false, rest: { duration: true } });
    expect(splitTopicVisibility({ duration: true })).toEqual({
      topic: undefined,
      rest: { duration: true },
    });
    expect(
      withoutTopicColumn([{ id: "duration" }, { id: TOPIC_COLUMN_ID }]),
    ).toEqual([{ id: "duration" }]);
  });
});

describe("a hand-off from a list narrowed to a topic", () => {
  it("carries the topic beside the list's filters", () => {
    const seed = { unit: "sessions", filters: [{ column_id: "status" }] };
    const filter = {
      lens: "want",
      topicId: REFUND.topic_id,
      name: "Refund",
    };
    expect(withTopicOfList(seed, filter, "Refund status")).toEqual({
      ...seed,
      topic: { lens: "want", topicId: REFUND.topic_id, name: "Refund status" },
    });
    expect(withTopicOfList(seed, filter, null).topic.name).toBe("Refund");
    expect(withTopicOfList(seed, null, "x")).toBe(seed);
  });
});
