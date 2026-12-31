import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { askSeed } from "src/sections/topics/why/whyApi";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: http.get },
}));

import AskChangeSplit from "../AskChangeSplit";
import { changeParam, changeSplits } from "../askChange";

const CONFIG = "config-1";
const QUESTION = {
  configId: CONFIG,
  question: "Did replies change?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const VERSION = "7f0c2a34-1111-4111-8111-111111111111";
const ONSET = "2026-12-06T00:00:00.000Z";
const SEED = {
  split: { lane: "prompt", value: VERSION, label: "Prompt v2.4" },
  windows: {
    before: ["2026-11-29T00:00:00.000Z", ONSET],
    after: [ONSET, "2026-12-13T00:00:00.000Z"],
  },
};
// The summary's `split`, as the server answers it (split_summary).
const side = (n, answers) => ({ n, answers: { [CONFIG]: answers } });
const answered = (by, withSide, without) => ({
  by: by.by,
  value: by.value ?? null,
  at: by.at ?? null,
  available: Boolean(withSide),
  with: withSide,
  without,
});
const SUMMARY = "/tracer/instant-eval/summary/";
const reads = () => http.get.mock.calls.filter(([url]) => url === SUMMARY);
const serve = (answer) =>
  http.get.mockImplementation((url, config) =>
    Promise.resolve({
      data:
        url === SUMMARY
          ? { result: { split: answer(JSON.parse(config.params.split)) } }
          : {},
    }),
  );
const show = (props = {}) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } })
      }
    >
      <AskChangeSplit
        projectId="p1"
        taskId="t1"
        tz="UTC"
        unit="traces"
        question={QUESTION}
        change={changeParam(SEED)}
        {...props}
      />
    </QueryClientProvider>,
  );

beforeEach(() => http.get.mockReset());

describe("what to compare", () => {
  it("is the version or model that leads the explanation, then its start", () => {
    const [version, start] = changeSplits(changeParam(SEED));
    expect(version).toEqual({
      split: { by: "prompt_version", value: VERSION },
      sides: ["Prompt v2.4", "Other versions"],
    });
    expect(start.split).toEqual({ by: "window", at: ONSET });
    expect(
      changeSplits(
        changeParam({ split: { lane: "model", value: "gpt-5", label: "" } }),
      ),
    ).toEqual([
      {
        split: { by: "model", value: "gpt-5" },
        sides: ["gpt-5", "Other models"],
      },
    ]);
  });
  it("is nothing for a question that is not about a change", () => {
    expect(changeParam(null)).toBeNull();
    expect(changeParam({ unit: "sessions", filters: [] })).toBeNull();
    expect(changeParam({ split: null, windows: null })).toBeNull();
    for (const raw of [null, "", "{", "[]", '"x"', '{"by":"user","value":"u"}'])
      expect(changeSplits(raw)).toEqual([]);
    expect(changeSplits('{"at":"not a time"}')).toEqual([]);
  });
  it("is read from the seed a change explanation hands over", () => {
    const seed = askSeed(
      {
        id: "why-1",
        request: {
          scope: { filters: [] },
          window: {
            start: "2026-11-29T00:00:00Z",
            end: "2026-12-13T00:00:00Z",
          },
        },
        result: {
          change: {
            onset: { t: "2026-12-06T00:00:00Z", delta: -0.2 },
            segments: [{ mean: 0.9 }],
          },
          cause_event_id: "event-1",
          events: [
            {
              id: "event-1",
              kind: "prompt",
              ref: VERSION,
              label: "Prompt v2.4",
            },
          ],
        },
      },
      "Did replies change?",
    );
    expect(changeSplits(changeParam(seed)).map(({ split }) => split)).toEqual([
      { by: "prompt_version", value: VERSION },
      { by: "window", at: ONSET },
    ]);
  });
});

describe("a question asked about a change", () => {
  it("shows the version's answers beside the other versions'", async () => {
    serve((by) =>
      answered(by, side(40, { Yes: 30, No: 10 }), side(60, { Yes: 6, No: 54 })),
    );
    show();
    expect(await screen.findByText("Prompt v2.4")).toBeVisible();
    expect(screen.getByText("75% Yes · 25% No")).toBeVisible();
    expect(screen.getByText("40 of 40 traces")).toBeVisible();
    expect(screen.getByText("Other versions")).toBeVisible();
    expect(screen.getByText("10% Yes · 90% No")).toBeVisible();
    expect(reads()).toHaveLength(1);
    expect(http.get).toHaveBeenCalledWith(
      SUMMARY,
      expect.objectContaining({
        params: {
          project_id: "p1",
          eval_task_id: "t1",
          tz: "UTC",
          split: JSON.stringify({ by: "prompt_version", value: VERSION }),
        },
      }),
    );
  });

  // The split by version is off, or no row names a linked version.
  it.each([
    ["unavailable", (by) => answered(by, null, null)],
    ["empty", (by) => answered(by, side(0, {}), side(100, { Yes: 50 }))],
  ])("compares before and after when the version is %s", async (_, first) => {
    serve((by) =>
      by.by === "window"
        ? answered(by, side(2, { Yes: 1 }), side(3, { No: 3 }))
        : first(by),
    );
    show();
    expect(await screen.findByText(/^Since /)).toBeVisible();
    expect(screen.getByText(/^Before /)).toBeVisible();
    expect(screen.getByText("1 of 2 traces")).toBeVisible();
    expect(screen.queryByText("Prompt v2.4")).toBeNull();
  });

  it("shows nothing without two sides to compare", async () => {
    serve((by) => answered(by, null, null));
    const { container } = show();
    await waitFor(() => expect(reads()).toHaveLength(2));
    expect(container).toBeEmptyDOMElement();
  });

  it("says when it could not be read, and tries again", async () => {
    http.get.mockRejectedValue({ statusCode: 400 });
    show();
    expect(await screen.findByText(/be compared/)).toBeVisible();
    serve((by) => answered(by, side(1, { Yes: 1 }), side(1, { No: 1 })));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Prompt v2.4")).toBeVisible();
  });

  it("reads nothing for any other run", () => {
    const { container } = show({ change: undefined });
    expect(container).toBeEmptyDOMElement();
    expect(reads()).toHaveLength(0);
  });
});
