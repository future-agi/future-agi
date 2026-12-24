import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import TopicExploreFold from "../TopicExploreFold";

// The fold with the real Explore views, answered with what the server
// sends for one topic: What moved steps from the project average to the
// topic, one per sub-topic (moved.py pull mode), and Evals vs users keeps
// the topic's own row (evals.py with topic_id).
const reads = vi.hoisted(() => ({ views: {}, calls: [] }));
vi.mock("../../live/liveApi", () => ({
  useLiveRead: (kind, params, enabled = true) => {
    reads.calls.push({ kind, params, enabled });
    return {
      data: enabled ? reads.views[params.view] : undefined,
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    };
  },
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSTANT_EVAL: "instant_eval" },
  useFeatureDenied: () => false,
}));
// The environments read sits in the Simulate API module, which loads the
// whole generated schema file; the views here only need its answer.
vi.mock("../loop/useLoopSteps", () => ({
  useSimulateReady: () => true,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const theme = createTheme({ palette: palette("light"), typography });
const TID = "8f3a51c2-0000-4000-8000-000000000001";
const SUB = "8f3a51c2-0000-4000-8000-000000000002";
const envelope = (view, patch) => ({
  view,
  lens: "want",
  title: "A view",
  scope_tag: "Refund status",
  answer: null,
  state: "ok",
  note: null,
  sorting_note: null,
  items: [],
  extra: {},
  ...patch,
});
const MOVED = envelope("moved", {
  title: "Why does this topic sit below average?",
  answer: { text: "Resolution 61% vs 78% · Late refund" },
  items: [
    { kind: "start", topic_id: null, name: "Project average", value: 0.78 },
    {
      kind: "topic",
      topic_id: SUB,
      name: "Late refund",
      value: -17,
      parts: { rate: -17, volume: 0 },
      is_new: false,
    },
    { kind: "end", topic_id: null, name: "Refund status", value: 0.61 },
  ],
  extra: {
    mode: "pull",
    start: { label: "Project average", value: 0.78 },
    end: { label: "Refund status", value: 0.61 },
    step_unit: "points",
    higher_is_better: true,
  },
});

beforeEach(() => {
  reads.views = { moved: MOVED, evals: envelope("evals", { items: [] }) };
  reads.calls = [];
  vi.restoreAllMocks();
  vi.spyOn(axios, "post").mockResolvedValue({ data: { result: null } });
});

describe("Explore this topic, with the real views", () => {
  it("reads each view for the topic and opens a sub-topic's step", async () => {
    const onOpenTopic = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <TopicExploreFold
              scope={{
                project_id: "p1",
                lens: "want",
                measure: "resolution_rate",
                start: "2026-11-18T00:00:00Z",
                end: "2026-12-02T00:00:00Z",
                compare: "prev7",
                filters: [],
              }}
              topicId={TID}
              measure={{ id: "resolution_rate", unit: "pct" }}
              onOpenTopic={onOpenTopic}
              focus="explore"
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    // The views load lazily, as on the page.
    const title = "Why does this topic sit below average?";
    expect(
      await screen.findByText(title, undefined, { timeout: 8000 }),
    ).toBeVisible();
    expect(
      screen.getByText("Resolution 61% vs 78% · Late refund"),
    ).toBeVisible();
    const views = reads.calls.filter((call) => call.kind === "explore");
    expect(views.map((call) => call.params.view)).toEqual(
      expect.arrayContaining(["moved", "evals"]),
    );
    expect(views.every((call) => call.params.topic_id === TID)).toBe(true);
    // On the topic's page the evals view asks the design's question.
    expect(
      await screen.findByText("Did your evals notice?", undefined, {
        timeout: 8000,
      }),
    ).toBeVisible();
    // No way back to the topics list from inside the fold.
    expect(screen.queryByRole("button", { name: /^Back to/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Late refund/ }));
    expect(onOpenTopic).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: SUB }),
      undefined,
    );
  });
});
