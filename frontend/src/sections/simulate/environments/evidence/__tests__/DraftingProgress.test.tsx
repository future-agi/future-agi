import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import axios from "src/utils/axios";
import { evidenceImportsKey } from "src/api/simulate-environments/evidenceImports";
import { evidenceReviewKey } from "src/api/simulate-environments/evidenceReview";
import {
  ENV,
  IMPORT,
  importUrl,
  progressOf,
  renderWithQuery,
  review,
  reviewCase,
  serve,
  type Routes,
} from "./evidenceTestKit";

const { default: DraftingProgress } = await import("../DraftingProgress");

// C1: an import drafts 20 at a time, in the Add scenarios drawer. Stop ends it
// between batches; "Retry the N left" shows the cost again before it starts.

const REVIEW = `GET ${importUrl("review/")}`;
const rows = (status: "drafted" | "queued" | "pending", n: number, from = 0) =>
  Array.from({ length: n }, (_, i) =>
    reviewCase({
      id: `${status}-${from + i}`,
      status,
      scenario_name: status === "drafted" ? `Draft ${from + i}` : "",
      source_ref: `session-${from + i}`,
    }),
  );

const show = (routes: Routes) => {
  const calls = serve(axios, routes);
  const onReview = vi.fn();
  const onClose = vi.fn();
  const rendered = renderWithQuery(
    <DraftingProgress
      env={ENV}
      importId={IMPORT}
      onReview={onReview}
      onClose={onClose}
    />,
  );
  return { ...calls, client: rendered.client, onReview, onClose };
};

// 45 cases: 20 drafted, the next 20 drafting, 5 queued.
const running = () => {
  const cases = [...rows("drafted", 20), ...rows("queued", 25, 20)];
  return review(cases, {
    progress: progressOf(cases, {
      queued: 5,
      drafting: 20,
      batches_done: 1,
      batches_total: 3,
    }),
  });
};

beforeEach(() => vi.restoreAllMocks());

describe("DraftingProgress", () => {
  it("names the case drafting now, the batch and its cost, and keeps closing safe", async () => {
    show({ [REVIEW]: running() });

    expect(await screen.findByText("Drafting 21 of 45…")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Import 22222222 · completed drafts are kept if you stop",
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("drafting-batch")).toHaveTextContent(
      "Batch 2 of 3 · 20 at a time · each batch uses credits",
    );
    expect(
      screen.getByText("Drafting goes on if you close this."),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("progress-row-drafted-0")).getByText("Drafted"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("progress-row-queued-20")).getByText("Queued"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Review 20 drafts" }),
    ).toBeEnabled();
  });

  it("stops between batches: one POST, then Stopping after this batch", async () => {
    const { post } = show({
      [REVIEW]: running(),
      [`POST ${importUrl("draft/stop/")}`]: running(),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Stop" }));

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(importUrl("draft/stop/"), {}),
    );
    expect(
      await screen.findByText("Stopping after this batch…"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop" })).toBeDisabled();
  });

  it("shows the cost of the cases left before it drafts them again", async () => {
    const cases = [...rows("drafted", 20), ...rows("pending", 25, 20)];
    const { post } = show({
      [REVIEW]: review(cases, {
        progress: progressOf(cases, { stopped: true, batches_done: 1 }),
      }),
      [`POST ${importUrl("draft/")}`]: review(cases),
    });
    expect(
      await screen.findByText("Stopped — 20 of 45 drafted"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Retry the 25 left" }));

    expect(screen.getByTestId("drafting-retry-warning")).toHaveTextContent(
      "Drafts 25 more in 2 batches of 20. Each batch uses credits.",
    );
    expect(post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Start drafting" }));

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(importUrl("draft/"), {
        all_pending: true,
      }),
    );
  });

  // The backend says why drafting stopped; the page passes its words on.
  it.each([
    ["user", "BACKEND-STOP-USER"],
    ["usage_limit", "BACKEND-STOP-USAGE"],
  ] as const)(
    "shows the backend's message when drafting stopped (%s)",
    async (reason, message) => {
      const cases = [...rows("drafted", 2), ...rows("pending", 3, 2)];
      show({
        [REVIEW]: review(cases, {
          progress: progressOf(cases, {
            stopped: true,
            stopped_reason: reason,
            stopped_message: message,
          }),
        }),
      });
      expect(await screen.findByTestId("drafting-stopped")).toHaveTextContent(
        message,
      );
    },
  );

  it("says nothing about a stop while drafting runs", async () => {
    show({ [REVIEW]: running() });
    await screen.findByText("Drafting 21 of 45…");
    expect(screen.queryByTestId("drafting-stopped")).toBeNull();
  });

  it("shows a blocked case's reason as a fixed sentence", async () => {
    const cases = [
      reviewCase({
        id: "b1",
        status: "blocked",
        reason_code: "no_starting_state",
        scenario_name: "",
        source_ref: "session-b1",
      }),
      ...rows("drafted", 1),
    ];
    show({ [REVIEW]: review(cases) });

    const row = await screen.findByTestId("progress-row-b1");
    expect(row).toHaveTextContent(
      "No starting state was recorded, and you chose to keep such cases blocked.",
    );
    expect(within(row).getByText("Blocked")).toBeInTheDocument();
    expect(row).not.toHaveTextContent("no_starting_state");
  });

  it("says why a case is not drafted: already in the environment, or its source gone", async () => {
    const cases = [
      reviewCase({ id: "u1", status: "duplicate", source_ref: "session-u1" }),
      reviewCase({ id: "u2", status: "unavailable", source_ref: "session-u2" }),
      ...rows("drafted", 1),
    ];
    show({ [REVIEW]: review(cases) });

    expect(await screen.findByTestId("progress-row-u1")).toHaveTextContent(
      "Already in this environment",
    );
    expect(screen.getByTestId("progress-row-u2")).toHaveTextContent(
      "Source gone",
    );
  });

  it("opens the review once drafting is done, and offers none before a draft", async () => {
    const done = rows("drafted", 3);
    const { onReview } = show({ [REVIEW]: review(done) });

    expect(await screen.findByText("3 drafts ready")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Review 3 drafts" }));
    expect(onReview).toHaveBeenCalled();
  });

  it("keeps Review off until one case is drafted", async () => {
    const cases = rows("queued", 3);
    show({
      [REVIEW]: review(cases, {
        progress: progressOf(cases, { batches_total: 1 }),
      }),
    });
    expect(
      await screen.findByRole("button", { name: "Review 0 drafts" }),
    ).toBeDisabled();
  });

  it("reports blocked cases instead of '0 drafts ready' when drafting fails", async () => {
    const cases = [
      reviewCase({
        id: "b1",
        status: "blocked",
        reason_code: "drafting_failed",
        scenario_name: "",
        source_ref: "transcript-1",
      }),
      reviewCase({
        id: "b2",
        status: "blocked",
        reason_code: "timed_out",
        scenario_name: "",
        source_ref: "transcript-2",
      }),
    ];
    show({ [REVIEW]: review(cases) });

    expect(
      await screen.findByText("2 cases couldn't be drafted"),
    ).toBeInTheDocument();
    expect(screen.queryByText("0 drafts ready")).toBeNull();
    expect(screen.getByTestId("progress-row-b1")).toHaveTextContent(
      "Drafting failed for this batch. Import the evidence again to retry.",
    );
    expect(screen.getByTestId("progress-row-b2")).toHaveTextContent(
      "Drafting took too long and stopped. Import the evidence again to retry.",
    );
    expect(
      screen.getByRole("button", { name: "Review 0 drafts" }),
    ).toBeDisabled();
  });

  it("invalidates open imports when drafting finishes or blocks", async () => {
    const queued = rows("queued", 1);
    const blocked = [
      reviewCase({
        id: "queued-0",
        status: "blocked",
        reason_code: "drafting_failed",
        scenario_name: "",
        source_ref: "session-0",
      }),
    ];
    let current = review(queued, {
      progress: progressOf(queued, {
        drafting: 1,
        queued: 0,
        batches_total: 1,
      }),
    });
    const { client } = show({ [REVIEW]: () => current });
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");

    expect(await screen.findByText("Drafting 1 of 1…")).toBeInTheDocument();
    expect(invalidateSpy).not.toHaveBeenCalledWith({
      queryKey: evidenceImportsKey(ENV.id),
    });

    current = review(blocked);
    await client.refetchQueries({
      queryKey: evidenceReviewKey(ENV.id, IMPORT),
    });

    expect(
      await screen.findByText("1 case couldn't be drafted"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: evidenceImportsKey(ENV.id),
      }),
    );
  });
});
