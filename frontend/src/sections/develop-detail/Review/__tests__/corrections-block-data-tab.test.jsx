// The Corrections block sits on the Data tab of every dataset, so it must
// cost and show nothing there until a correction waits for a decision.
import React from "react";
import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import CorrectionsBlock from "../CorrectionsBlock";

const http = vi.hoisted(() => ({ get: vi.fn(), patch: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  return { ...real, default: { ...real.default, ...http } };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/toast", () => ({
  default: () => {},
  notify: () => {},
}));
vi.mock("src/sections/common/Runs/useRescore", () => ({
  planRescore: async () => ({ dataset_version: 6 }),
  useRescore: () => ({ request: () => {}, dialog: null }),
}));

const correction = (status) => ({
  id: "c1",
  row_id: "r1",
  row_label: "Row 1",
  column_id: "k1",
  column_name: "expected",
  before: "a",
  current: "a",
  after: "b",
  status,
});
const RUNS = {
  results: [
    {
      run_id: "a",
      label: "#1A",
      experiment_id: "x1",
      status: "Completed",
      dataset_version: { number: 5 },
      metric_keys: ["eval:correctness"],
    },
  ],
  metric_defs: [
    { key: "eval:correctness", name: "Correctness", user_eval_id: "u1" },
  ],
  count: 1,
  offset: 0,
  has_more: false,
  next: null,
};

let client;
let answer;
const readsOf = (part) =>
  http.get.mock.calls.filter(([url]) => String(url).includes(part));
const open = async (props) => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<CorrectionsBlock datasetId="ds-1" {...props} />, {
    queryClient: client,
  });
  await waitFor(() => expect(readsOf("/corrections/")).toHaveLength(1));
  await waitFor(() => expect(client.isFetching()).toBe(0));
};

beforeEach(() => {
  answer = { corrections: [], can_apply: true };
  http.patch.mockReset();
  http.get.mockReset().mockImplementation(async (url) => {
    if (String(url).includes("/runs/"))
      return { data: { status: true, result: RUNS } };
    if (answer instanceof Error) throw answer;
    return { data: { status: true, result: answer } };
  });
});

describe("Corrections block on the Data tab", () => {
  it.each([
    ["no corrections", [], true],
    ["only decided corrections", ["applied", "dismissed"], true],
    ["a waiting correction of somebody else's dataset", ["suggested"], false],
  ])("does not read the run list for %s", async (_, statuses, canApply) => {
    answer = { corrections: statuses.map(correction), can_apply: canApply };
    await open();
    expect(readsOf("/runs/")).toHaveLength(0);
  });

  it("reads the run list, without an error toast, for an owner with a waiting correction", async () => {
    answer.corrections = [correction("suggested")];
    await open();
    await waitFor(() => expect(readsOf("/runs/")).toHaveLength(1));
    client
      .getQueryCache()
      .getAll()
      .forEach((q) => expect(q.meta).toEqual({ errorHandled: true }));
  });

  it("leaves the page when nothing waits, but stays in a review", async () => {
    answer.corrections = [correction("applied")];
    await open();
    expect(screen.queryByTestId("corrections-block")).toBeNull();
    http.get.mockClear();
    await open({ queueId: "q1" });
    expect(screen.getByTestId("corrections-block")).toBeInTheDocument();
  });

  it("keeps the re-score door after the last correction is saved", async () => {
    answer.corrections = [correction("suggested")];
    await open();
    // The door needs the run list, which is read after the corrections.
    await waitFor(() => expect(readsOf("/runs/")).toHaveLength(1));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    http.patch.mockImplementation(async () => {
      answer = { ...answer, corrections: [correction("applied")] };
      return { data: { result: { applied_version: 6 } } };
    });
    fireEvent.click(screen.getByRole("button", { name: "Save 1 correction" }));
    expect(await screen.findByTestId("corrections-rescore")).toBeVisible();
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Save 1 correction" }),
      ).toBeNull(),
    );
    expect(screen.getByTestId("corrections-rescore")).toBeVisible();
  });

  it("shows nothing where the server has no corrections route, and an error otherwise", async () => {
    answer = Object.assign(new Error("gone"), { statusCode: 404 });
    await open();
    expect(screen.queryByText("Could not load corrections.")).toBeNull();
    http.get.mockClear();
    answer = Object.assign(new Error("down"), { statusCode: 500 });
    await open();
    expect(screen.getByText("Could not load corrections.")).toBeVisible();
  });
});
