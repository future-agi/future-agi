import type { ReactElement } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import axios from "src/utils/axios";
import {
  ENV,
  ENVS,
  IMPORT,
  caseDetail,
  importUrl,
  refusal,
  renderWithQuery,
  review,
  reviewCase,
  serve,
  type Routes,
} from "./evidenceTestKit";

vi.mock("src/api/contracts/api-surface", async (importOriginal) =>
  (await import("./evidenceTestKit")).withNewRoutes(
    (await importOriginal()) as never,
  ),
);
const snackbar = vi.hoisted(() => ({ enqueue: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useSnackbar: () => ({
    enqueueSnackbar: snackbar.enqueue,
    closeSnackbar: vi.fn(),
  }),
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
    expect(snackbar.enqueue).toHaveBeenCalledWith(
      "5 drafted scenarios waiting for your review — they join the suite once you add them.",
      { variant: "info" },
    );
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

  it("asks for one ticked draft before either add", async () => {
    open(routesFor(review([five[0]])));
    const list = await screen.findByTestId("draft-list");
    fireEvent.click(within(list).getByRole("checkbox"));

    const add = screen.getByRole("button", { name: "Add 0 to the suite" });
    expect(add).toBeDisabled();
    expect(await tooltipOf(add)).toBe("Tick at least one draft.");
    expect(
      screen.getByRole("button", { name: "Add 0 and run Epoch" }),
    ).toBeDisabled();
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

    expect(
      await screen.findByText("Drafting took too long and stopped."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/timed_out/)).toBeNull();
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

    fireEvent.click(
      screen.getByRole("button", { name: "Merge 2 — every source is kept" }),
    );

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(importUrl("merge/"), {
        case_ids: ["c1", "c2"],
        keep: "c1",
      }),
    );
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
    open(routesFor(review(cases)));
    const run = await screen.findByRole("button", {
      name: "Add 5 and run Epoch",
    });
    expect(run).toBeDisabled();
    expect(await tooltipOf(run)).toBe(
      "Wait for drafting to finish, or stop it, then Run Epoch.",
    );
    expect(screen.getByTestId("draft-list-drafting")).toHaveTextContent(
      "Drafting runs 20 at a time. These join the list as they finish.",
    );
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
    const started = review(five, {
      epoch: {
        state: "measuring",
        job_id: "job-1",
        baseline_run_id: "run-1",
        baseline_run_test_id: "test-1",
        fix_run_id: null,
        ending: null,
      },
    });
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
    expect(viewRun.getAttribute("href")).toContain("/runs/test-1/run-1");
  });

  it("shows a refused Run Epoch in the confirm", async () => {
    open(
      routesFor(review(five), {
        [`POST ${importUrl("run-epoch/")}`]: refusal(
          "Pick at least two scenarios to run Epoch on.",
        ),
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Add 5 and run Epoch" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Run Epoch" }));

    expect(
      await screen.findByText("Pick at least two scenarios to run Epoch on."),
    ).toBeInTheDocument();
    expect(screen.getByTestId("run-epoch-confirm")).toBeInTheDocument();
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
});
