import type { ReactElement } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import axios from "src/utils/axios";
import {
  BASELINE_RUN,
  BASELINE_TEST,
  ENV,
  ENVS,
  FIX_RUN,
  IMPORT,
  caseDetail,
  epochOf,
  importUrl,
  progressOf,
  refusal,
  renderWithQuery,
  review,
  reviewCase,
  serve,
  type Routes,
} from "./evidenceTestKit";

const snackbar = vi.hoisted(() => ({
  enqueue: vi.fn(),
  close: vi.fn(),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useSnackbar: () => ({
    enqueueSnackbar: snackbar.enqueue,
    closeSnackbar: snackbar.close,
  }),
}));
// SideDrawer reads matchMedia, whose setup mock vi.restoreAllMocks() below empties.
vi.mock("../../components/usePrefersReducedMotion", () => ({
  default: () => false,
}));
const capability = vi.hoisted(() => ({ allowed: true }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useFeatureAllowed: () => ({ ...capability, isLoading: false }),
}));

const { default: EvidenceReviewDrawer } = await import(
  "../EvidenceReviewDrawer"
);

// C2: drafts on the left, one draft on the right, the add at the foot. It
// reads the light review, and one draft's detail when that row opens.

const DRAFTS = `${ENVS}drafts/`;
const caseUrl = (id: string) => importUrl(`cases/${id}/`);

const five = [
  reviewCase({ id: "c1", scenario_name: "Refund a cancelled order" }),
  reviewCase({ id: "c2", scenario_name: "Change a delivery address" }),
  reviewCase({ id: "c3", scenario_name: "Cancel a subscription" }),
  reviewCase({ id: "c4", scenario_name: "Reset a password" }),
  reviewCase({ id: "c5", scenario_name: "Quote a fare" }),
];

const routesFor = (data = review(five), extra: Routes = {}): Routes => ({
  [`GET ${importUrl("review/")}`]: data,
  [`GET ${DRAFTS}`]: {},
  ...Object.fromEntries(
    data.cases.map((one) => [
      `GET ${caseUrl(one.id)}`,
      caseDetail({ id: one.id, status: one.status }),
    ]),
  ),
  ...extra,
});

const open = (routes: Routes = routesFor()) => {
  const calls = serve(axios, routes);
  const onClose = vi.fn();
  renderWithQuery(
    <EvidenceReviewDrawer
      envId={ENV.id}
      importId={IMPORT}
      open
      onClose={onClose}
    />,
  );
  return { ...calls, onClose };
};

const footer = () => screen.getByTestId("evidence-review-footer");
const tooltipOf = async (button: HTMLElement) => {
  fireEvent.mouseOver(button.closest("span") as HTMLElement);
  return (await screen.findByRole("tooltip")).textContent;
};

beforeEach(() => {
  vi.restoreAllMocks();
  snackbar.enqueue.mockReset();
  snackbar.close.mockReset();
  capability.allowed = true;
});

describe("EvidenceReviewDrawer", () => {
  it("opens two panes: every draft ticked on the left, the first draft on the right", async () => {
    open();

    expect(await screen.findByText("Review imported evidence")).toBeVisible();
    const list = await screen.findByTestId("draft-list");
    expect(
      within(list)
        .getAllByRole("checkbox")
        .map((box) => (box as HTMLInputElement).checked),
    ).toEqual([true, true, true, true, true]);
    expect(
      within(list).getByRole("checkbox", {
        name: "Include Refund a cancelled order in this add",
      }),
    ).toBeInTheDocument();
    expect(within(list).getAllByText("Session 7a21be04")).toHaveLength(5);
    expect(await screen.findByTestId("draft-detail-c1")).toBeInTheDocument();
    expect(footer()).toHaveTextContent("5 of 5 drafted scenarios selected");
    expect(snackbar.enqueue).not.toHaveBeenCalled();
  });

  it("adds only the ticked drafts", async () => {
    const { post } = open(
      routesFor(review(five), {
        [`POST ${importUrl("add/")}`]: { saved: true, evidence_import: {} },
      }),
    );
    const list = await screen.findByTestId("draft-list");
    fireEvent.click(
      within(list).getByRole("checkbox", {
        name: "Include Change a delivery address in this add",
      }),
    );
    fireEvent.click(
      within(list).getByRole("checkbox", {
        name: "Include Reset a password in this add",
      }),
    );
    fireEvent.click(
      within(list).getByRole("checkbox", {
        name: "Include Quote a fare in this add",
      }),
    );
    expect(footer()).toHaveTextContent("2 of 5 drafted scenarios selected");

    fireEvent.click(screen.getByRole("button", { name: "Add 2 to the suite" }));

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        importUrl("add/"),
        expect.objectContaining({ case_ids: ["c1", "c3"] }),
      ),
    );
  });

  it("asks for one ticked draft before either add, and hides Run Epoch below 3 failing cases", async () => {
    open(routesFor(review(five.slice(0, 3))));
    const list = await screen.findByTestId("draft-list");
    const boxes = within(list).getAllByRole("checkbox");
    // Unticking one leaves 2 failing cases (< 3): Run Epoch hides with a hint.
    fireEvent.click(boxes[0]);
    expect(screen.queryByRole("button", { name: /run Epoch/i })).toBeNull();
    expect(screen.getByTestId("epoch-min-hint")).toHaveTextContent(
      "An Epoch needs at least 3 failing cases. Add 1 more to run one.",
    );

    // Unticking the rest reaches 0: both buttons disabled with "Tick at least one draft."
    fireEvent.click(boxes[1]);
    fireEvent.click(boxes[2]);
    const add = screen.getByRole("button", { name: "Add 0 to the suite" });
    expect(add).toBeDisabled();
    expect(await tooltipOf(add)).toBe("Tick at least one draft.");
    expect(
      screen.getByRole("button", { name: "Add 0 and run Epoch" }),
    ).toBeDisabled();
  });

  it("restores a rejected draft via Undo remove and shows Update environment on blocked cases", async () => {
    const rejectedCase = reviewCase({
      id: "r1",
      status: "rejected",
      reason: "Duplicate of existing scenario",
      scenario_name: "Rejected refund",
    });
    const blockedCase = reviewCase({
      id: "b2",
      status: "blocked",
      reason_code: "not_drafted",
      scenario_name: "Blocked case",
    });
    const { post } = open(
      routesFor(review([rejectedCase, blockedCase]), {
        [`POST ${importUrl("unreject/")}`]: review([
          { ...rejectedCase, status: "drafted", reason: "" },
          blockedCase,
        ]),
      }),
    );
    const detail = await screen.findByTestId("draft-detail-r1");
    fireEvent.click(
      within(detail).getByRole("button", { name: "Undo remove" }),
    );
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(importUrl("unreject/"), {
        case_ids: ["r1"],
      }),
    );

    const list = screen.getByTestId("draft-list");
    fireEvent.click(within(list).getByText("Blocked case"));
    const blockedDetail = await screen.findByTestId("draft-detail-b2");
    expect(
      within(blockedDetail).getByRole("link", { name: "Update environment" }),
    ).toHaveAttribute("target", "_blank");
  });

  it("shows reproducing progress banner and per-case reproduction badge", async () => {
    const cases = [
      reviewCase({
        id: "rep1",
        scenario_name: "Double charge refund",
        reproduction: {
          status: "reproduced",
          trials: 3,
          passed: 1,
          failed: 2,
          errored: 0,
        },
      }),
    ];
    open(
      routesFor(
        review(cases, {
          source_kind: "error_feed",
          reproducing: true,
          reproduce_trials: 3,
          reproduce_progress: {
            total: 2,
            done: 1,
            reproduced: 1,
            not_reproduced: 0,
            inconclusive: 0,
            failed: 0,
          },
        }),
      ),
    );
    expect(
      await screen.findByTestId("evidence-reproducing-banner"),
    ).toHaveTextContent(
      "Checking 1 of 2 drafted scenarios on today's agent (3 trials each)…",
    );
    expect(
      within(screen.getByTestId("draft-row-rep1")).getByText("Reproduced 2/3"),
    ).toBeInTheDocument();
  });

  it("shows a blocked case with a fixed sentence, never its code, and counts it", async () => {
    open(
      routesFor(
        review([
          reviewCase({
            id: "b1",
            status: "blocked",
            reason_code: "timed_out",
            scenario_name: "",
            name: "Late refund call",
          }),
          five[0],
        ]),
      ),
    );
    expect(await screen.findByTestId("blocked-callout")).toHaveTextContent(
      "1 case couldn't be drafted. Open one to see why, then import it again to retry.",
    );
    const row = screen.getByTestId("draft-row-b1");
    expect(within(row).getByText("Blocked")).toBeInTheDocument();
    expect(within(row).queryByRole("checkbox")).toBeNull();

    fireEvent.click(within(row).getByText("Late refund call"));

    const detail = await screen.findByTestId("draft-detail-b1");
    expect(
      await within(detail).findByText(
        "Drafting took too long and stopped. Import the evidence again to retry.",
      ),
    ).toBeInTheDocument();
    expect(
      within(detail).queryByRole("link", { name: "Update environment" }),
    ).toBeNull();
    expect(screen.queryByText(/timed_out/)).toBeNull();
  });

  it("hides Update environment and gives retry guidance on drafting_failed", async () => {
    open(
      routesFor(
        review([
          reviewCase({
            id: "b-fail",
            status: "blocked",
            reason_code: "drafting_failed",
            scenario_name: "",
            name: "Failed batch call",
          }),
        ]),
      ),
    );
    const detail = await screen.findByTestId("draft-detail-b-fail");
    expect(
      await within(detail).findByText(
        "Drafting failed for this batch. Import the evidence again to retry.",
      ),
    ).toBeInTheDocument();
    expect(
      within(detail).queryByRole("link", { name: "Update environment" }),
    ).toBeNull();
  });

  it("rejects a draft only with a reason, and keeps the reason", async () => {
    const { post } = open(
      routesFor(review(five), {
        [`POST ${importUrl("reject/")}`]: review(five.slice(1)),
      }),
    );
    const detail = await screen.findByTestId("draft-detail-c1");
    fireEvent.click(within(detail).getByRole("button", { name: "Remove" }));

    const reject = within(detail).getByRole("button", { name: "Reject draft" });
    expect(reject).toBeDisabled();
    fireEvent.change(
      within(detail).getByRole("textbox", {
        name: "Why reject it (kept in the import's history)",
      }),
      { target: { value: "Same as the first refund case" } },
    );
    fireEvent.click(reject);

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(importUrl("reject/"), {
        case_ids: ["c1"],
        reason: "Same as the first refund case",
      }),
    );
  });

  it("suggests a merge for drafts of one situation, keeping the first", async () => {
    const pair = [
      reviewCase({ id: "m1", scenario_name: "Refund — card payment" }),
      reviewCase({ id: "m2", scenario_name: "Refund — gift card" }),
      reviewCase({ id: "m3", scenario_name: "Change an address" }),
    ];
    const { post } = open(
      routesFor(review(pair), {
        [`POST ${importUrl("merge/")}`]: review(pair),
      }),
    );
    const suggestion = await screen.findByTestId("merge-suggestion");
    expect(suggestion).toHaveTextContent(
      "1 set of drafts look like the same situation.",
    );

    fireEvent.click(
      within(suggestion).getByRole("button", {
        name: "Merge 2 — every source is kept",
      }),
    );
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Merge 2",
      }),
    );

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(importUrl("merge/"), {
        case_ids: ["m1", "m2"],
        keep: "m1",
      }),
    );
  });

  it("merges any ticked drafts from the selection bar", async () => {
    const { post } = open(
      routesFor(review(five.slice(0, 3)), {
        [`POST ${importUrl("merge/")}`]: review(five.slice(0, 3)),
      }),
    );
    const list = await screen.findByTestId("draft-list");
    fireEvent.click(
      within(list).getByRole("checkbox", {
        name: "Include Cancel a subscription in this add",
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Merge 2" }));

    // A merge can't be undone: nothing is sent before its confirm.
    const confirm = await screen.findByRole("dialog");
    expect(confirm).toHaveTextContent("Merge 2 drafts?");
    expect(confirm).toHaveTextContent("A merge can't be undone.");
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(within(confirm).getByRole("button", { name: "Merge 2" }));

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(importUrl("merge/"), {
        case_ids: ["c1", "c2"],
        keep: "c1",
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("keeps a refused merge in its confirm, with the backend's reason", async () => {
    open(
      routesFor(review(five.slice(0, 2)), {
        [`POST ${importUrl("merge/")}`]: refusal(
          "That draft changed. Read the review again.",
        ),
      }),
    );
    await screen.findByTestId("draft-list");
    fireEvent.click(screen.getByRole("button", { name: "Merge 2" }));
    const confirm = await screen.findByRole("dialog");
    fireEvent.click(within(confirm).getByRole("button", { name: "Merge 2" }));

    expect(
      await within(confirm).findByText(
        "That draft changed. Read the review again.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBe(confirm);
    expect(snackbar.enqueue).not.toHaveBeenCalledWith(
      "2 drafts merged into one",
      expect.anything(),
    );
  });

  it("ticks only the drafts the list draws, until Select all names them all", async () => {
    const many = Array.from({ length: 302 }, (_, i) =>
      reviewCase({ id: `d${i}`, scenario_name: `Case ${i}` }),
    );
    const { post } = open(
      routesFor(review(many), {
        [`POST ${importUrl("add/")}`]: { saved: true, evidence_import: {} },
      }),
    );
    const list = await screen.findByTestId("draft-list");
    expect(within(list).getAllByRole("checkbox")).toHaveLength(300);
    expect(footer()).toHaveTextContent("300 of 302 drafted scenarios selected");

    fireEvent.click(
      screen.getByRole("button", { name: "Add 300 to the suite" }),
    );
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const sent = (post.mock.calls[0][1] as { case_ids: string[] }).case_ids;
    expect(sent).toHaveLength(300);
    expect(sent).not.toContain("d300");

    fireEvent.click(
      within(footer()).getByRole("button", { name: "Select all 302 drafts" }),
    );
    expect(footer()).toHaveTextContent("302 of 302 drafted scenarios selected");

    fireEvent.click(
      within(screen.getByTestId("draft-list-more")).getByRole("button", {
        name: "Show 2 more",
      }),
    );
    expect(within(list).getAllByRole("checkbox")).toHaveLength(302);
    expect(screen.queryByTestId("draft-list-more")).toBeNull();
  });

  it("shows what the record shows as a value, not a dead control", async () => {
    open();
    const detail = await screen.findByTestId("draft-detail-c1");
    expect(await within(detail).findByTestId("draft-shows")).toHaveTextContent(
      "Failure",
    );
    expect(
      within(detail).queryByRole("button", { name: "Failure" }),
    ).toBeNull();
  });

  it("labels a case the environment already holds and one whose source is gone", async () => {
    open(
      routesFor(
        review([
          five[0],
          reviewCase({ id: "u1", status: "duplicate", name: "Repeat call" }),
          reviewCase({ id: "u2", status: "unavailable", name: "Gone call" }),
        ]),
      ),
    );
    await screen.findByTestId("draft-list");
    expect(
      within(screen.getByTestId("draft-row-u1")).getByText(
        "Already in this environment",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("draft-row-u2")).getByText("Source gone"),
    ).toBeInTheDocument();
  });

  it("says why Run Epoch is off: the environment's blocker", async () => {
    const blocker =
      "This environment has unsaved changes. Save or discard them, then Run Epoch.";
    open(
      routesFor(
        review(five, {
          epoch_blocker: { code: "unsaved_changes", message: blocker },
        }),
      ),
    );
    const run = await screen.findByRole("button", {
      name: "Add 5 and run Epoch",
    });
    expect(run).toBeDisabled();
    expect(await tooltipOf(run)).toBe(blocker);
    expect(
      screen.getByRole("button", { name: "Add 5 to the suite" }),
    ).toBeEnabled();
  });

  it("says why Run Epoch is off while a batch still drafts", async () => {
    const cases = [...five, reviewCase({ id: "q1", status: "queued" })];
    open(
      routesFor(
        review(cases, { progress: progressOf(cases, { batch_size: 10 }) }),
      ),
    );
    const run = await screen.findByRole("button", {
      name: "Add 5 and run Epoch",
    });
    expect(run).toBeDisabled();
    expect(await tooltipOf(run)).toBe(
      "Wait for drafting to finish, or stop it, then Run Epoch.",
    );
    expect(screen.getByTestId("draft-list-drafting")).toHaveTextContent(
      "Drafting runs 10 at a time. These join the list as they finish.",
    );
  });

  it("starts the drafting of an import that was left before it began", async () => {
    const waiting = Array.from({ length: 30 }, (_, i) =>
      reviewCase({ id: `w${i}`, status: "pending" }),
    );
    const drafting = waiting.map((one) => ({ ...one, status: "queued" }));
    const { post } = open(
      routesFor(review(waiting), {
        [`POST ${importUrl("draft/")}`]: review(drafting as typeof waiting),
      }),
    );

    const news = await screen.findByTestId("waiting-to-draft");
    expect(news).toHaveTextContent("30 cases are not drafted yet.");
    expect(news).toHaveTextContent(
      "Drafts 30 more in 2 batches of 20. Each batch uses credits.",
    );
    fireEvent.click(within(news).getByRole("button", { name: "Draft them" }));

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(importUrl("draft/"), {
        all_pending: true,
      }),
    );
  });

  it("says nothing of waiting cases while drafting runs or none waits", async () => {
    const cases = [
      ...five,
      reviewCase({ id: "q1", status: "queued" }),
      reviewCase({ id: "p1", status: "pending" }),
    ];
    open(routesFor(review(cases)));
    await screen.findByTestId("draft-list");
    expect(screen.queryByTestId("waiting-to-draft")).toBeNull();
  });

  it("says why Run Epoch is off when the plan lacks Epoch", async () => {
    capability.allowed = false;
    open();
    const run = await screen.findByRole("button", {
      name: "Add 5 and run Epoch",
    });
    expect(run).toBeDisabled();
    expect(await tooltipOf(run)).toBe("Your plan doesn't include Epoch.");
  });

  it("names a draft's actor clearly and a redaction by its replacement", async () => {
    open();
    const detail = await screen.findByTestId("draft-detail-c1");
    expect(
      await within(detail).findByText("Caller · simulated person"),
    ).toBeInTheDocument();
    expect(
      within(detail).getByText("Fake value · e.g. Person B"),
    ).toBeInTheDocument();
  });

  it("opens the source in a new tab, never this one", async () => {
    open();
    const detail = await screen.findByTestId("draft-detail-c1");
    const link = within(detail).getByRole("link", {
      name: "Open in Observe ↗",
    });
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("runs Epoch on the ticked drafts and keeps the review open, with View run in a new tab", async () => {
    const started = review(
      five.map((one) => ({ ...one, status: "added" as const })),
      {
        epoch: epochOf({
          baseline_run_id: BASELINE_RUN,
          baseline_run_test_id: BASELINE_TEST,
        }),
      },
    );
    const { post, onClose } = open(
      routesFor(review(five), {
        [`POST ${importUrl("run-epoch/")}`]: started,
      }),
    );
    const list = await screen.findByTestId("draft-list");
    fireEvent.click(
      within(list).getByRole("checkbox", {
        name: "Include Quote a fare in this add",
      }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Add 4 and run Epoch" }),
    );

    const confirm = await screen.findByTestId("run-epoch-confirm");
    expect(screen.getByText("Run Epoch on 4 scenarios")).toBeInTheDocument();
    expect(confirm).toHaveTextContent(
      "Every other case of this import is discarded, including ones not drafted yet.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Run Epoch" }));

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        importUrl("run-epoch/"),
        expect.objectContaining({
          case_ids: ["c1", "c2", "c3", "c4"],
          surfaces: ["prompt"],
          budget_credits: 1500,
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("run-epoch-confirm")).toBeNull(),
    );
    expect(screen.getByTestId("evidence-review")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();

    const [text, options] = snackbar.enqueue.mock.calls.at(-1) as [
      string,
      { action: ReactElement },
    ];
    expect(text).toBe(
      "Running the 4 scenarios on the current version first. The Epoch starts when that run finishes.",
    );
    render(options.action);
    const viewRun = screen.getByRole("link", { name: "View run" });
    expect(viewRun).toHaveAttribute("target", "_blank");
    expect(viewRun.getAttribute("href")).toContain(
      `/runs/${BASELINE_TEST}/${BASELINE_RUN}`,
    );
    // The review now shows the Epoch, with the baseline in a new tab.
    const status = screen.getByTestId("epoch-measuring");
    const baseline = within(status).getByRole("link", {
      name: "View baseline run ↗",
    });
    expect(baseline).toHaveAttribute("target", "_blank");
    expect(baseline).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("starts Run Epoch with no View run while the baseline has no page yet", async () => {
    open(
      routesFor(review(five), {
        [`POST ${importUrl("run-epoch/")}`]: review(five, { epoch: epochOf() }),
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Add 5 and run Epoch" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Run Epoch" }));

    await waitFor(() => expect(snackbar.enqueue).toHaveBeenCalledTimes(1));
    const [, options] = snackbar.enqueue.mock.calls.at(-1) as [
      string,
      { action?: ReactElement },
    ];
    expect(options.action).toBeUndefined();
    const status = await screen.findByTestId("epoch-measuring");
    expect(within(status).queryByRole("link")).toBeNull();
  });

  it("shows a refused Run Epoch in the confirm, and reads the review again", async () => {
    const { get } = open(
      routesFor(review(five), {
        [`POST ${importUrl("run-epoch/")}`]: refusal("BACKEND-REFUSAL"),
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Add 5 and run Epoch" }),
    );
    const reads = () =>
      get.mock.calls.filter(([url]) => url === importUrl("review/")).length;
    const before = reads();
    fireEvent.click(await screen.findByRole("button", { name: "Run Epoch" }));

    expect(await screen.findByText("BACKEND-REFUSAL")).toBeInTheDocument();
    expect(screen.getByTestId("run-epoch-confirm")).toBeInTheDocument();
    await waitFor(() => expect(reads()).toBe(before + 1));
  });

  // After Run Epoch every kept case is added and the rest discarded: nothing
  // is left to tick, and the backend says what to do next.
  const kept = [
    reviewCase({ id: "k1", status: "added", scenario_name: "Kept one" }),
    reviewCase({ id: "d1", status: "discarded", scenario_name: "Dropped" }),
  ];

  it("shows an Epoch under way, linking its runs in new tabs", async () => {
    open(
      routesFor(
        review(kept, {
          epoch: epochOf({
            state: "launched",
            baseline_run_id: BASELINE_RUN,
            baseline_run_test_id: BASELINE_TEST,
            fix_run_id: FIX_RUN,
          }),
          epoch_blocker: { code: "epoch_active", message: "BACKEND-ACTIVE" },
        }),
      ),
    );
    const status = await screen.findByTestId("epoch-launched");
    expect(status).toHaveTextContent(
      "The Epoch is running on the kept scenarios.",
    );
    const epoch = within(status).getByRole("link", { name: "View Epoch ↗" });
    expect(epoch.getAttribute("href")).toContain(`/improvements/${FIX_RUN}`);
    for (const link of within(status).getAllByRole("link")) {
      expect(link).toHaveAttribute("target", "_blank");
      expect(link).toHaveAttribute("rel", "noopener noreferrer");
    }
    // The Epoch block explains the wait; the refusal isn't said twice.
    expect(screen.queryByTestId("epoch-blocker")).toBeNull();
  });

  it("shows the backend's ending and what to do next, and offers no dead end", async () => {
    open(
      routesFor(
        review(kept, {
          epoch: epochOf({
            state: "ended",
            ending: {
              code: "issue_epoch_timed_out",
              message: "BACKEND-ENDING",
            },
          }),
          epoch_blocker: {
            code: "evidence_nothing_to_run",
            message: "BACKEND-NOTHING-TO-RUN",
          },
        }),
      ),
    );
    expect(await screen.findByTestId("epoch-ended")).toHaveTextContent(
      "BACKEND-ENDING",
    );
    expect(screen.getByTestId("epoch-blocker")).toHaveTextContent(
      "BACKEND-NOTHING-TO-RUN",
    );
    // Nothing to tick: the added and discarded cases say so instead.
    const list = screen.getByTestId("draft-list");
    expect(within(list).queryByRole("checkbox")).toBeNull();
    expect(
      within(screen.getByTestId("draft-row-k1")).getByText("Added"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("draft-row-d1")).getByText("Discarded"),
    ).toBeInTheDocument();
    // The button's reason is the backend's, not "tick one".
    const run = screen.getByRole("button", { name: "Add 0 and run Epoch" });
    expect(run).toBeDisabled();
    expect(await tooltipOf(run)).toBe("BACKEND-NOTHING-TO-RUN");
  });

  it("shows a human-readable simulation-run notice for failing_case imports, never raw enum text", async () => {
    open(
      routesFor(
        review(five.slice(0, 3), {
          source_kind: "failing_case",
          simulated: true,
          production: false,
        }),
      ),
    );
    const provenance = await screen.findByTestId("evidence-provenance");
    expect(provenance).toHaveTextContent(
      "These variations come from a simulation run, so they make tests, never regression tests: no customer did this.",
    );
    expect(provenance).not.toHaveTextContent("failing_case");
  });

  it("says a failed read and retries it", async () => {
    const { get } = open({
      [`GET ${importUrl("review/")}`]: refusal("boom", 500),
      [`GET ${DRAFTS}`]: {},
    });
    expect(
      await screen.findByRole("button", { name: /retry/i }),
    ).toBeInTheDocument();
    const reads = get.mock.calls.filter(
      ([url]) => url === importUrl("review/"),
    ).length;
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    await waitFor(() =>
      expect(
        get.mock.calls.filter(([url]) => url === importUrl("review/")).length,
      ).toBe(reads + 1),
    );
  });

  it("anchors action toasts at top-center and replaces prior toasts instead of stacking over the footer CTA", async () => {
    let keySeq = 0;
    snackbar.enqueue.mockImplementation(() => `toast-${++keySeq}`);

    open(
      routesFor(review(five), {
        [`POST ${importUrl("reject/")}`]: review([
          reviewCase({
            id: "c1",
            scenario_name: "Refund a cancelled order",
            status: "rejected",
          }),
          ...five.slice(1),
        ]),
        [`POST ${importUrl("unreject/")}`]: review(five),
        [`POST ${importUrl("add/")}`]: { saved: true, evidence_import: {} },
      }),
    );

    await screen.findByTestId("draft-detail-c1");

    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    fireEvent.change(
      screen.getByLabelText("Why reject it (kept in the import's history)"),
      { target: { value: "Duplicate of an existing test" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "Reject draft" }));

    await waitFor(() =>
      expect(snackbar.enqueue).toHaveBeenCalledWith(
        "Draft rejected",
        expect.objectContaining({
          variant: "info",
          anchorOrigin: { vertical: "top", horizontal: "center" },
        }),
      ),
    );

    const detail = await screen.findByTestId("draft-detail-c1");
    fireEvent.click(
      within(detail).getByRole("button", { name: "Undo remove" }),
    );

    await waitFor(() =>
      expect(snackbar.enqueue).toHaveBeenCalledWith(
        "Draft restored",
        expect.objectContaining({
          variant: "success",
          anchorOrigin: { vertical: "top", horizontal: "center" },
        }),
      ),
    );
    expect(snackbar.close).toHaveBeenCalledWith("toast-1");

    fireEvent.click(
      screen.getByRole("button", { name: /Add .* to the suite/i }),
    );

    await waitFor(() =>
      expect(snackbar.enqueue).toHaveBeenCalledWith(
        expect.stringContaining("added to the suite"),
        expect.objectContaining({
          variant: "success",
          anchorOrigin: { vertical: "top", horizontal: "center" },
        }),
      ),
    );
    expect(snackbar.close).toHaveBeenCalledWith("toast-2");
  });

  it("keeps terminal add success toast alive after drawer closes and unmounts while dismissing transient action toast", async () => {
    let keySeq = 0;
    snackbar.enqueue.mockImplementation(() => `toast-${++keySeq}`);

    serve(
      axios,
      routesFor(review(five), {
        [`POST ${importUrl("reject/")}`]: review([
          reviewCase({
            id: "c1",
            scenario_name: "Refund a cancelled order",
            status: "rejected",
          }),
          ...five.slice(1),
        ]),
        [`POST ${importUrl("add/")}`]: { saved: true, evidence_import: {} },
      }),
    );

    const { rerender, unmount, client } = renderWithQuery(
      <EvidenceReviewDrawer envId={ENV.id} importId={IMPORT} open />,
    );

    await screen.findByTestId("draft-detail-c1");
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    fireEvent.change(
      screen.getByLabelText("Why reject it (kept in the import's history)"),
      { target: { value: "Duplicate of an existing test" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "Reject draft" }));

    await waitFor(() =>
      expect(snackbar.enqueue).toHaveBeenCalledWith(
        "Draft rejected",
        expect.anything(),
      ),
    );

    // Closing while only the transient reject toast is active dismisses it.
    rerender(
      <QueryClientProvider client={client}>
        <EvidenceReviewDrawer envId={ENV.id} importId={IMPORT} open={false} />
      </QueryClientProvider>,
    );
    expect(snackbar.close).toHaveBeenCalledWith("toast-1");

    // Reopen, trigger terminal Add toast, then close and unmount: terminal toast survives.
    snackbar.close.mockClear();
    rerender(
      <QueryClientProvider client={client}>
        <EvidenceReviewDrawer envId={ENV.id} importId={IMPORT} open />
      </QueryClientProvider>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /Add .* to the suite/i }),
    );
    await waitFor(() =>
      expect(snackbar.enqueue).toHaveBeenCalledWith(
        expect.stringContaining("added to the suite"),
        expect.objectContaining({ variant: "success" }),
      ),
    );
    const addToastKey = `toast-${keySeq}`;
    snackbar.close.mockClear();

    rerender(
      <QueryClientProvider client={client}>
        <EvidenceReviewDrawer envId={ENV.id} importId={IMPORT} open={false} />
      </QueryClientProvider>,
    );
    unmount();
    expect(snackbar.close).not.toHaveBeenCalledWith(addToastKey);
  });
});
