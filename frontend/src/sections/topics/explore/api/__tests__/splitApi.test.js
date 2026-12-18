import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({ contracted: true }));

vi.mock("src/utils/axios", () => ({ default: { post: vi.fn() } }));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template) => {
    if (!state.contracted) {
      throw new Error(`API path is not in generated contract: ${template}`);
    }
    return template;
  },
}));
vi.mock("../topicsKeys", () => ({
  topicsKeys: { split: (pid, body) => ["topics", pid, "split", body] },
}));
vi.mock("../../useTopicsRefetchInterval", () => ({
  useTopicsRefetchInterval: () => false,
}));

import axios from "src/utils/axios";
import {
  SPLIT_PATH,
  SPLIT_SUGGEST_PATH,
  cutMiddle,
  measureWord,
  nextViewForSplit,
  propertyFromSuggestion,
  relatedFilter,
  splitBadge,
  splitEligibility,
  toSplitProperty,
  useSplitSuggestions,
  useTopicsSplit,
} from "../splitApi";

const ID = "Per-session ID: can’t be split";
const LIST = "List: can’t be split";
const DATE = "Date: can’t be split";
const TEXT = "Free text: can’t be split";
const METRIC = "Metric: can’t be split";

const ok = { eligible: true, reason: null };
const no = (reason) => ({ eligible: false, reason });

function wrapper({ children }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return React.createElement(QueryClientProvider, { client }, children);
}

beforeEach(() => {
  state.contracted = true;
  vi.mocked(axios.post).mockReset();
});

describe("splitEligibility on picker properties", () => {
  it.each([
    [{ id: "model", name: "Model", category: "system", type: "string" }, ok],
    [
      { id: "latency", name: "Latency", category: "system", type: "number" },
      no(METRIC),
    ],
    [
      { id: "trace_id", name: "Trace ID", category: "system", type: "string" },
      no(ID),
    ],
    [
      { id: "user_id", name: "User ID", category: "system", type: "string" },
      ok,
    ],
    [
      { id: "user.id", name: "user.id", category: "attribute", type: "string" },
      ok,
    ],
    [
      { id: "tags", name: "tags", category: "attribute", type: "array" },
      no(LIST),
    ],
    [
      { id: "signup", name: "signup", category: "attribute", type: "date" },
      no(DATE),
    ],
    [
      { id: "note", name: "Note", category: "annotation", type: "text" },
      no(TEXT),
    ],
    // A whole message is free text, though typed as a string.
    [
      { id: "input", name: "Input", category: "system", type: "string" },
      no(TEXT),
    ],
    [
      { id: "output", name: "Output", category: "system", type: "string" },
      no(TEXT),
    ],
    [
      { id: "input", name: "input", category: "attribute", type: "string" },
      ok,
    ],
    [
      {
        id: "cfg-1",
        name: "Score",
        category: "eval",
        type: "number",
        outputType: "SCORE",
      },
      no(METRIC),
    ],
    [
      {
        id: "cfg-2",
        name: "Pass",
        category: "eval",
        type: "string",
        outputType: "PASS_FAIL",
      },
      ok,
    ],
    [
      { id: "lab-1", name: "Thumbs", category: "annotation", type: "thumbs" },
      ok,
    ],
    [
      { id: "lab-2", name: "Stars", category: "annotation", type: "number" },
      no(METRIC),
    ],
    [
      { id: "retries", name: "retries", category: "attribute", type: "number" },
      ok,
    ],
    [
      {
        id: "annotator",
        name: "Annotator",
        category: "annotation",
        type: "annotator",
      },
      no(LIST),
    ],
    [
      {
        id: "gen_ai.tool.call.id",
        name: "gen_ai.tool.call.id",
        category: "attribute",
        type: "string",
      },
      no(ID),
    ],
  ])("%o", (property, expected) => {
    expect(splitEligibility(property)).toEqual(expected);
  });
});

describe("splitEligibility on E14 properties", () => {
  it.each([
    [{ key: "model", type: "system", value_type: "string" }, ok],
    [{ key: "latency", type: "system", value_type: "number" }, no(METRIC)],
    [{ key: "trace_id", type: "system", value_type: "string" }, no(ID)],
    [{ key: "user_id", type: "system", value_type: "string" }, ok],
    [{ key: "tags", type: "attribute", value_type: "array" }, no(LIST)],
    [{ key: "signup", type: "attribute", value_type: "date" }, no(DATE)],
    [{ key: "note", type: "annotation", value_type: "text" }, no(TEXT)],
    [{ key: "cfg-1", type: "eval", value_type: "number" }, no(METRIC)],
    [{ key: "cfg-2", type: "eval", value_type: "string" }, ok],
    [{ key: "retries", type: "attribute", value_type: "number" }, ok],
    [{ key: "annotator", type: "annotation", value_type: "string" }, no(LIST)],
  ])("%o", (property, expected) => {
    expect(splitEligibility(property)).toEqual(expected);
  });

  it("refuses nothing to read", () => {
    expect(splitEligibility(null).eligible).toBe(false);
  });
});

describe("split properties", () => {
  it("maps a picked property to the E14 shape", () => {
    expect(
      toSplitProperty({
        id: "model",
        name: "Model",
        category: "system",
        type: "string",
      }),
    ).toEqual({
      key: "model",
      type: "system",
      value_type: "string",
      label: "Model",
    });
    expect(
      toSplitProperty({
        id: "metadata.plan_tier",
        name: "metadata.plan_tier",
        category: "attribute",
        type: "string",
      }),
    ).toEqual({
      key: "metadata.plan_tier",
      type: "attribute",
      value_type: "string",
      label: "metadata.plan_tier",
    });
    expect(
      toSplitProperty({
        id: "retries",
        name: "retries",
        category: "attribute",
        type: "number",
      }).value_type,
    ).toBe("number");
    expect(
      toSplitProperty({
        id: "beta",
        name: "beta",
        category: "attribute",
        type: "boolean",
      }).value_type,
    ).toBe("bool");
    expect(
      toSplitProperty({
        id: "cfg",
        name: "Tone",
        category: "eval",
        type: "string",
      }).type,
    ).toBe("eval");
    expect(
      toSplitProperty({
        id: "x",
        name: "x",
        category: "dataset",
        type: "string",
      }).type,
    ).toBe("attribute");
    expect(toSplitProperty(null)).toBeNull();
  });

  it("reads a suggestion as a System field or an attribute", () => {
    expect(
      propertyFromSuggestion({
        key: "prompt_version",
        label: "Prompt Version",
      }),
    ).toEqual({
      key: "prompt_version",
      type: "system",
      value_type: "string",
      label: "Prompt Version",
    });
    expect(
      propertyFromSuggestion({ key: "plan_tier", label: "plan_tier" }).type,
    ).toBe("attribute");
  });

  it("names each kind of property", () => {
    expect(splitBadge({ key: "model", type: "system" })).toBe("System");
    expect(splitBadge({ id: "cfg", category: "eval" })).toBe("Eval");
    expect(splitBadge({ key: "lab", type: "annotation" })).toBe("Annotation");
    expect(splitBadge({ key: "plan_tier", type: "attribute" })).toBe(
      "Attribute",
    );
  });

  it("cuts a dotted key in the middle and keeps both ends", () => {
    const cut = cutMiddle("gen_ai.server.time_to_first_token", 22);
    expect(cut).toBe("gen_ai.ser…first_token");
    expect(cut.startsWith("gen_ai")).toBe(true);
    expect(cut.endsWith("first_token")).toBe(true);
    expect(cut.length).toBeLessThanOrEqual(22);
    expect(cutMiddle("model", 22)).toBe("model");
    expect(cutMiddle("abcdefghijklmnopqrstuvwxyz", 11)).toBe("abcde…vwxyz");
  });

  it("keeps the last dotted part of a long key", () => {
    expect(cutMiddle("gen_ai.server.time_to_first_token", 26)).toBe(
      "gen_ai…time_to_first_token",
    );
  });

  it("switches to the bars only from views that can't draw a split", () => {
    const split = { key: "model" };
    [
      "overtime",
      "heatmap",
      "table",
      "map",
      "explore:moved",
      "explore:trends",
    ].forEach((view) => expect(nextViewForSplit(view, split)).toBe("bars"));
    expect(nextViewForSplit("bars", split)).toBeUndefined();
    expect(nextViewForSplit(undefined, split)).toBeUndefined();
    expect(nextViewForSplit("explore:hurt", split)).toBeUndefined();
    expect(nextViewForSplit("overtime", null)).toBeUndefined();
  });

  it("treats Provider as a filter on Model", () => {
    const provider = { column_id: "provider", filter_config: {} };
    const model = { column_id: "model", filter_config: {} };
    const tier = { column_id: "plan_tier", filter_config: {} };
    expect(relatedFilter(provider, "model")).toBe(true);
    expect(relatedFilter(model, "provider")).toBe(true);
    expect(relatedFilter(model, "model")).toBe(true);
    expect(relatedFilter(tier, "model")).toBe(false);
    expect(
      relatedFilter(
        { column_id: "llm.prompt_template.version" },
        "prompt_version",
      ),
    ).toBe(true);
  });

  it("words a measure for the Suggested tip", () => {
    expect(measureWord("Resolution rate")).toBe("resolution");
    expect(measureWord("Eval · Tone rate")).toBe("tone");
  });
});

const BODY = {
  project_id: "p1",
  lens: "want",
  measure: "resolution_rate",
  start: null,
  end: null,
  filters: [],
  source: "live",
  run_id: null,
  topic_ids: null,
  property: {
    key: "plan_tier",
    type: "attribute",
    value_type: "string",
    label: "plan_tier",
  },
};

describe("useTopicsSplit", () => {
  it("posts the body to the split path and returns its result", async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: { result: { rows: [] } } });
    const { result } = renderHook(() => useTopicsSplit(BODY), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ rows: [] });
    expect(axios.post).toHaveBeenCalledWith(
      SPLIT_PATH,
      BODY,
      expect.anything(),
    );
  });

  it("stays off without a property", () => {
    renderHook(() => useTopicsSplit({ ...BODY, property: null }), { wrapper });
    renderHook(() => useTopicsSplit(null), { wrapper });
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("stays off on a report sample without its run", () => {
    renderHook(
      () =>
        useTopicsSplit({ ...BODY, source: "insights_report", run_id: null }),
      { wrapper },
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("fails the read, not the render, while the path is not contracted", async () => {
    state.contracted = false;
    const { result } = renderHook(() => useTopicsSplit(BODY), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error.message).toMatch(/not in generated contract/);
    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("useSplitSuggestions", () => {
  const SUGGEST = {
    project_id: "p1",
    lens: "want",
    measure: "resolution_rate",
    start: null,
    end: null,
    filters: [],
    source: "live",
    run_id: null,
    topic_id: null,
  };

  it("posts to the suggest path", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { suggested: [] } },
    });
    const { result } = renderHook(() => useSplitSuggestions(SUGGEST), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ suggested: [] });
    expect(axios.post).toHaveBeenCalledWith(
      SPLIT_SUGGEST_PATH,
      SUGGEST,
      expect.anything(),
    );
  });

  it("reads nothing while the picker is closed", () => {
    renderHook(() => useSplitSuggestions(null), { wrapper });
    expect(axios.post).not.toHaveBeenCalled();
  });
});
