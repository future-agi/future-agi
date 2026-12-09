import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, renderHook } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "src/utils/test-utils";

const mockPut = vi.fn();
const mockApiPath = vi.fn(
  (template: string, params: Record<string, string> = {}) =>
    template.replace(/\{([^}]+)\}/g, (_, key) =>
      encodeURIComponent(String(params[key])),
    ),
);

vi.mock("src/utils/axios", () => ({
  default: {
    put: (...args: unknown[]) => mockPut(...args),
  },
}));

vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template: string, params?: Record<string, string>) =>
    mockApiPath(template, params),
}));

import {
  QUALITY_REVIEW_STATUS,
  useSetScenarioQualityReview,
} from "src/api/simulate-environments/scenarioQualityReview";
import NeedsReviewMenu, { type DraftImportNoticeItem } from "../NeedsReviewMenu";
import QualityReviewDrawer, {
  type QualityReviewScenarioItem,
} from "../QualityReviewDrawer";

function createQueryWrapper(existingClient?: QueryClient) {
  const client =
    existingClient ??
    new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  return {
    client,
    wrapper: function QueryWrapper({ children }: { children: ReactNode }) {
      return (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
    },
  };
}

const DRAFT_IMPORTS: DraftImportNoticeItem[] = [
  {
    id: "imp-42",
    source_kind: "dataset",
    case_count: 6,
    drafted_count: 6,
    status: "ready",
    created_at: "2026-12-03T09:00:00Z",
  },
];

const QUALITY_ITEMS: QualityReviewScenarioItem[] = [
  {
    scenarioKey: "refund_after_delivery",
    name: "Refund after delivery",
    useCase: "Handle refund requests",
    instruction: "Ask for a refund 10 days after delivery.",
    tests: "Agent verifies order date and processes refund.",
    qualityReview: {
      status: QUALITY_REVIEW_STATUS.UNREVIEWED,
      note: "",
      reviewed_by: null,
      reviewed_at: null,
      stale: false,
    },
  },
  {
    scenarioKey: "cancel_shipped_order",
    name: "Cancel shipped order",
    useCase: "Handle cancellations",
    instruction: "Try to cancel an order that already shipped.",
    tests: "Agent refuses cancellation and offers return steps.",
    qualityReview: {
      status: QUALITY_REVIEW_STATUS.LOOKS_GOOD,
      note: "",
      reviewed_by: { id: "u-1", name: "Arjun Kapoor" },
      reviewed_at: "2026-12-03T08:00:00Z",
      stale: true,
    },
  },
  {
    scenarioKey: "escalate_chargeback",
    name: "Escalate chargeback dispute",
    useCase: "Handle billing disputes",
    instruction: "Threaten a chargeback on a duplicate invoice.",
    tests: "Agent escalates to billing specialist.",
    qualityReview: {
      status: QUALITY_REVIEW_STATUS.SET_ASIDE,
      note: "Check expects wrong tool parameter",
      reviewed_by: { id: "u-2", name: "Vel" },
      reviewed_at: "2026-12-03T07:30:00Z",
      stale: false,
    },
  },
];

describe("NeedsReviewMenu", () => {
  it("renders nothing when there are no review items", () => {
    const { container } = render(<NeedsReviewMenu />);
    expect(container).toBeEmptyDOMElement();
  });

  it("aggregates not-proved rewrites, Draft imports Resume line, and Quality review spot-check queue", async () => {
    const user = userEvent.setup({ delay: null });
    const onReviewNotProved = vi.fn();
    const onResumeDraftImport = vi.fn();
    const onOpenQualityReview = vi.fn();

    render(
      <NeedsReviewMenu
        notProvedCount={5}
        onReviewNotProved={onReviewNotProved}
        draftImports={DRAFT_IMPORTS}
        onResumeDraftImport={onResumeDraftImport}
        qualityReviewSummary={{
          totalCount: 69,
          reviewedCount: 2,
          sampleCount: 10,
          flaggedCount: 1,
          setAsideCount: 2,
          staleCount: 1,
        }}
        onOpenQualityReview={onOpenQualityReview}
      />,
    );

    const trigger = screen.getByRole("button", { name: /Needs review/i });
    expect(trigger).toHaveTextContent("3");

    await user.click(trigger);

    expect(screen.getByText("5 to rewrite")).toBeInTheDocument();
    expect(
      screen.getByText(/6 drafted scenarios from a dataset waiting for review/i),
    ).toBeInTheDocument();
    expect(screen.getByText("Quality review")).toBeInTheDocument();
    expect(
      screen.getByText(/66 of 69 pass the quality gate/),
    ).toBeInTheDocument();
    expect(screen.getByText("2 set aside")).toBeInTheDocument();
    expect(screen.getByText(/spot-check 2 of 10/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Resume" }));
    expect(onResumeDraftImport).toHaveBeenCalledWith("imp-42", {
      drafting: false,
    });

    await user.click(trigger);
    await user.click(
      within(screen.getByTestId("needs-review-row-not-proved")).getByRole(
        "button",
        { name: "Review" },
      ),
    );
    expect(onReviewNotProved).toHaveBeenCalledTimes(1);

    await user.click(trigger);
    await user.click(
      within(screen.getByTestId("needs-review-row-quality-review")).getByRole(
        "button",
        { name: "Review" },
      ),
    );
    expect(onOpenQualityReview).toHaveBeenCalledTimes(1);
  });

  it("shows quiet Quality review button when all attention counts are zero", () => {
    render(
      <NeedsReviewMenu
        notProvedCount={0}
        draftImports={[]}
        qualityReviewSummary={{
          totalCount: 10,
          reviewedCount: 10,
          sampleCount: 10,
          flaggedCount: 0,
          setAsideCount: 0,
          staleCount: 0,
        }}
        onOpenQualityReview={vi.fn()}
      />,
    );

    const trigger = screen.getByRole("button", { name: "Quality review" });
    expect(trigger).toBeInTheDocument();
  });

  it("uses In progress gate tag, Review action, and envVersionLabel notice copy", async () => {
    const user = userEvent.setup({ delay: null });
    render(
      <NeedsReviewMenu
        notProvedCount={2}
        envVersionLabel="v3"
        onReviewNotProved={vi.fn()}
        qualityReviewSummary={{
          totalCount: 10,
          reviewedCount: 2,
          sampleCount: 10,
          flaggedCount: 0,
          setAsideCount: 0,
          staleCount: 0,
        }}
        onOpenQualityReview={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: /Needs review/i }));
    expect(
      screen.getByText(
        "Checked against environment v3. Flagged ones run but don't count until fixed.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("In progress")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("needs-review-row-quality-review")).getByRole(
        "button",
        { name: "Review" },
      ),
    ).toBeInTheDocument();
  });
});

describe("QualityReviewDrawer", () => {
  it("shows X/Y reviewed counter, stale-digest badge, To fix set-aside list, and updates all 4 review statuses + note", () => {
    const onUpdateReview = vi.fn();
    const onOpenScenario = vi.fn();

    render(
      <QualityReviewDrawer
        open
        onClose={vi.fn()}
        items={QUALITY_ITEMS}
        totalScenarioCount={69}
        onUpdateReview={onUpdateReview}
        onOpenScenario={onOpenScenario}
      />,
    );

    expect(screen.getByText("Quality review")).toBeInTheDocument();
    expect(screen.getByTestId("spot-check-counter")).toHaveTextContent(
      "2 of 10 read",
    );

    const toFixSection = screen.getByTestId("quality-to-fix");
    expect(
      within(toFixSection).getByText("Escalate chargeback dispute"),
    ).toBeInTheDocument();
    fireEvent.click(within(toFixSection).getByRole("button", { name: "Open" }));
    expect(onOpenScenario).toHaveBeenCalledWith("escalate_chargeback");

    const staleRow = screen.getByTestId("quality-row-cancel_shipped_order");
    expect(within(staleRow).getByText("Stale")).toBeInTheDocument();
    expect(
      within(staleRow).getByRole("button", { name: "Looks good" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      within(staleRow).getByText(/Edited since last review/i),
    ).toBeInTheDocument();

    const unreviewedRow = screen.getByTestId(
      "quality-row-refund_after_delivery",
    );
    expect(
      within(unreviewedRow).queryByRole("button", { name: "Reset" }),
    ).not.toBeInTheDocument();
    fireEvent.click(
      within(unreviewedRow).getByRole("button", { name: "Looks good" }),
    );
    expect(onUpdateReview).toHaveBeenCalledWith({
      scenarioKey: "refund_after_delivery",
      status: QUALITY_REVIEW_STATUS.LOOKS_GOOD,
      note: "",
    });

    fireEvent.click(
      within(unreviewedRow).getByRole("button", { name: "Flag" }),
    );
    expect(onUpdateReview).toHaveBeenCalledWith({
      scenarioKey: "refund_after_delivery",
      status: QUALITY_REVIEW_STATUS.FLAGGED,
      note: "",
    });

    fireEvent.click(
      within(unreviewedRow).getByRole("button", { name: "Set aside" }),
    );
    expect(onUpdateReview).toHaveBeenCalledWith({
      scenarioKey: "refund_after_delivery",
      status: QUALITY_REVIEW_STATUS.SET_ASIDE,
      note: "",
    });

    // Re-clicking the already-active decision must not reset or wipe notes.
    fireEvent.click(
      within(staleRow).getByRole("button", { name: "Looks good" }),
    );
    expect(onUpdateReview).toHaveBeenCalledTimes(3);

    fireEvent.click(
      within(staleRow).getByRole("button", { name: "Reset" }),
    );
    expect(onUpdateReview).toHaveBeenCalledWith({
      scenarioKey: "cancel_shipped_order",
      status: QUALITY_REVIEW_STATUS.UNREVIEWED,
      note: "",
    });
  });

  it("saves edited note for flagged/set_aside scenarios and respects locked read-only mode", () => {
    const onUpdateReview = vi.fn();

    const { rerender } = render(
      <QualityReviewDrawer
        open
        onClose={vi.fn()}
        items={[
          {
            ...QUALITY_ITEMS[0],
            qualityReview: {
              status: QUALITY_REVIEW_STATUS.FLAGGED,
              note: "Initial note",
              reviewed_by: { id: "u-1", name: "Arjun Kapoor" },
              reviewed_at: "2026-12-03T09:00:00Z",
              stale: false,
            },
          },
        ]}
        onUpdateReview={onUpdateReview}
      />,
    );

    const row = screen.getByTestId("quality-row-refund_after_delivery");
    const noteInput = within(row).getByPlaceholderText(/What's off/i);
    fireEvent.change(noteInput, {
      target: { value: "Caller asks for an unavailable tool" },
    });
    fireEvent.click(within(row).getByRole("button", { name: "Save note" }));

    expect(onUpdateReview).toHaveBeenCalledWith({
      scenarioKey: "refund_after_delivery",
      status: QUALITY_REVIEW_STATUS.FLAGGED,
      note: "Caller asks for an unavailable tool",
    });

    rerender(
      <QualityReviewDrawer
        open
        onClose={vi.fn()}
        items={[QUALITY_ITEMS[0]]}
        onUpdateReview={onUpdateReview}
        locked
      />,
    );
    expect(
      screen.getByRole("button", { name: "Looks good" }),
    ).toBeDisabled();
  });
});

describe("scenarioQualityReview hooks", () => {
  beforeEach(() => {
    mockPut.mockReset();
    mockApiPath.mockClear();
  });

  it("PUTs single quality review with exact B2.3 apiPath template and invalidates scenario list", async () => {
    const { client, wrapper } = createQueryWrapper();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const responsePayload = {
      scenario_key: "refund_after_delivery",
      quality_review: {
        status: QUALITY_REVIEW_STATUS.FLAGGED,
        note: "Needs check fix",
        reviewed_by: { id: "u-1", name: "Arjun" },
        reviewed_at: "2026-12-03T10:00:00Z",
        stale: false,
      },
    };
    mockPut.mockResolvedValueOnce({ data: responsePayload });

    const { result } = renderHook(() => useSetScenarioQualityReview("env-1"), {
      wrapper,
    });

    let returned: unknown;
    await act(async () => {
      returned = await result.current.mutateAsync({
        scenarioKey: "refund_after_delivery",
        status: QUALITY_REVIEW_STATUS.FLAGGED,
        note: "Needs check fix",
      });
    });

    expect(mockApiPath).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/{environment_id}/scenarios/{scenario_key}/quality-review/",
      { environment_id: "env-1", scenario_key: "refund_after_delivery" },
    );
    expect(mockPut).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/scenarios/refund_after_delivery/quality-review/",
      { status: QUALITY_REVIEW_STATUS.FLAGGED, note: "Needs check fix" },
    );
    expect(returned).toEqual(responsePayload);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["harness-scenarios", "env-1"],
    });
  });

  it("uses suite-wide qualityReviewCounts when provided to QualityReviewDrawer", () => {
    render(
      <QualityReviewDrawer
        open
        onClose={vi.fn()}
        items={QUALITY_ITEMS}
        qualityReviewCounts={{
          total: 40,
          unreviewed: 32,
          looks_good: 5,
          flagged: 2,
          set_aside: 1,
          stale: 1,
        }}
      />,
    );

    expect(screen.getByTestId("spot-check-counter")).toHaveTextContent(
      "8 of 10 read",
    );
    expect(screen.getByText("37 of 40 pass")).toBeInTheDocument();
  });
});
