import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "src/utils/test-utils";

import {
  SOURCE,
  llmSpan,
  traceDetail,
} from "src/sections/workbench/createPrompt/Playground/__tests__/spanRerunCompare.fixtures";

// Traces > an LLM span > Actions. "Rerun and compare" makes the same prompt
// draft as "Iterate in prompt workbench" and opens it in the Playground with
// the source span named in the URL; the existing action is unchanged.

const mocks = vi.hoisted(() => ({
  spanPaneProps: vi.fn(),
  navigate: vi.fn(),
  mutate: vi.fn(),
  data: null,
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    isError: false,
    data: mocks.data,
  }),
}));
vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
}));
vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: () => ({ isLoading: false }),
}));
vi.mock("src/api/develop/prompt", () => ({
  useCreatePromptDraft: (options) => ({
    isPending: false,
    mutate: (vars) => {
      mocks.mutate(vars);
      options?.onSuccess?.(
        { data: { result: { root_template: "draft-1" } } },
        vars,
      );
    },
  }),
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../TraceTreeV2", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPaneProps(props);
    return null;
  },
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

function renderDrawer(props = {}) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        open
        onClose={vi.fn()}
        traceId={SOURCE.traceId}
        projectId={SOURCE.projectId}
        initialSpanId={SOURCE.spanId}
        {...props}
      />
    </QueryClientProvider>,
  );
}

function openActions() {
  const { onAction } = mocks.spanPaneProps.mock.lastCall[0];
  act(() => onAction("_open", document.body));
}

const withoutModel = (span) => ({
  ...span,
  model: undefined,
  span_attributes: Object.fromEntries(
    Object.entries(span.span_attributes).filter(
      ([k]) => k !== "llm.model_name",
    ),
  ),
});

describe("TraceDetailDrawerV2 rerun and compare", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Element.prototype.scrollIntoView = vi.fn();
    const storage = new Map();
    vi.stubGlobal("localStorage", {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    });
    // No model, so the draft is made without a catalog lookup.
    mocks.data = {
      ...traceDetail,
      observation_spans: [
        { observation_span: withoutModel(llmSpan), children: [] },
      ],
    };
  });
  afterEach(() => vi.unstubAllGlobals());

  it("offers Rerun and compare next to the workbench action for an LLM span", () => {
    renderDrawer();
    openActions();
    const items = screen.getAllByRole("menuitem").map((i) => i.textContent);
    const at = items.indexOf("Iterate in prompt workbench");
    expect(at).toBeGreaterThan(-1);
    expect(items[at + 1]).toBe("Rerun and compare");
  });

  it("is not offered for a span that is not an LLM call", () => {
    mocks.data = {
      ...traceDetail,
      observation_spans: [
        {
          observation_span: { ...llmSpan, observation_type: "tool" },
          children: [],
        },
      ],
    };
    renderDrawer();
    openActions();
    expect(
      screen.queryByRole("menuitem", { name: "Rerun and compare" }),
    ).toBeNull();
  });

  it("makes the same draft and opens the Playground with the source span", async () => {
    renderDrawer();
    openActions();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Rerun and compare" }),
    );

    await vi.waitFor(() => expect(mocks.navigate).toHaveBeenCalledTimes(1));
    expect(mocks.mutate).toHaveBeenCalledTimes(1);
    const draft = mocks.mutate.mock.lastCall[0];
    expect(draft.messages.map((m) => m.role)).toEqual(["system", "user"]);

    const url = new URL(mocks.navigate.mock.lastCall[0], "http://x");
    expect(url.pathname).toBe("/dashboard/workbench/create/draft-1");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      tab: "Playground",
      compareSpan: SOURCE.spanId,
      compareTrace: SOURCE.traceId,
      compareProject: SOURCE.projectId,
    });
  });

  it("leaves Iterate in prompt workbench as it was", async () => {
    renderDrawer();
    openActions();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Iterate in prompt workbench" }),
    );
    await vi.waitFor(() => expect(mocks.navigate).toHaveBeenCalledTimes(1));
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/workbench/create/draft-1?tab=Playground",
    );
  });

  it("opens a span's saved prompt with the source span too", () => {
    mocks.data = {
      ...traceDetail,
      observation_spans: [
        {
          observation_span: { ...llmSpan, prompt_template_id: "tmpl-9" },
          children: [],
        },
      ],
    };
    renderDrawer();
    openActions();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Rerun and compare" }),
    );
    expect(mocks.mutate).not.toHaveBeenCalled();
    const url = new URL(mocks.navigate.mock.lastCall[0], "http://x");
    expect(url.pathname).toBe("/dashboard/workbench/create/tmpl-9");
    expect(url.searchParams.get("compareSpan")).toBe(SOURCE.spanId);
    expect(url.searchParams.get("compareTrace")).toBe(SOURCE.traceId);
    expect(url.searchParams.get("compareProject")).toBe(SOURCE.projectId);
  });
});
