import { Typography } from "@mui/material";
import { within } from "@testing-library/react";
import React from "react";
import { describe, expect, test, it, vi, beforeEach } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import QueueAgreementTab from "../queue-agreement-tab";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  useQueueAgreement: vi.fn(),
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useQueueAgreement: (...args) => mocks.useQueueAgreement(...args),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

const mockAgreementData = {
  overall_agreement: 0.85,
  labels: {
    "label-1": {
      label_name: "Relevance",
      label_type: "categorical",
      agreement_pct: 0.8,
      cohens_kappa: 0.75,
      disagreement_count: 25,
      disagreement_items: [
        "3fa85f64-5717-4562-b3fc-2c963f66af00",
        "7bc12d34-5717-4562-b3fc-2c963f66af01",
        "9ef56a78-5717-4562-b3fc-2c963f66af02",
      ],
    },
    "label-2": {
      label_name: "Tone",
      label_type: "categorical",
      agreement_pct: 1.0,
      cohens_kappa: 1.0,
      disagreement_count: 0,
      disagreement_items: [],
    },
    "label-3": {
      label_name: "Grammar",
      label_type: "categorical",
      agreement_pct: 0.9,
      cohens_kappa: 0.85,
      disagreement_count: 2,
      disagreement_items: [
        "4fa85f64-5717-4562-b3fc-2c963f66af10",
        "8de91a23-5717-4562-b3fc-2c963f66af11",
      ],
    },
  },
  annotator_pairs: [
    {
      annotator_1_id: "user-1",
      annotator_2_id: "user-2",
      agreement_pct: 0.85,
      total_comparisons: 20,
    },
  ],
};

describe("QueueAgreementTab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.useQueueAgreement.mockReturnValue({
      data: mockAgreementData,
      isLoading: false,
    });
  });

  it("renders LoadingScreen when agreement data is loading", () => {
    mocks.useQueueAgreement.mockReturnValue({
      data: undefined,
      isLoading: true,
    });

    render(<QueueAgreementTab queueId="queue-1" />);

    const status = screen.getByRole("status");
    expect(status).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByText("Overall Agreement")).not.toBeInTheDocument();
  });

  it("renders agreement overview, label table, and makes non-zero disagreements interactive while zero stays non-interactive", async () => {
    render(<QueueAgreementTab queueId="queue-1" />);

    // Overall agreement card
    expect(screen.getByText("Overall Agreement")).toBeInTheDocument();
    expect(screen.getAllByText("85.0%").length).toBeGreaterThanOrEqual(1);

    // Per-label rows
    expect(screen.getByText("Relevance")).toBeInTheDocument();
    expect(screen.getByText("Tone")).toBeInTheDocument();

    // Non-zero disagreement count is interactive with aria attributes
    const trigger = screen.getByRole("button", {
      name: "25 disagreements for Relevance",
    });
    expect(trigger).toBeInTheDocument();
    expect(trigger).toHaveAttribute("id", "disagreement-trigger-label-1");
    expect(trigger).toHaveAttribute("aria-haspopup", "dialog");
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    // Zero disagreement count is plain text (not a button)
    expect(screen.getByText("0")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "0" })).not.toBeInTheDocument();
  });

  it("opens popover on click with heading, truncated short IDs, and aria-labelledby", async () => {
    const user = userEvent.setup();
    render(<QueueAgreementTab queueId="queue-1" />);

    const trigger = screen.getByRole("button", {
      name: "25 disagreements for Relevance",
    });
    await user.click(trigger);

    expect(trigger).toHaveAttribute("aria-expanded", "true");

    // Popover heading
    expect(screen.getByText("Disagreed Items: Relevance")).toBeInTheDocument();

    const popover = screen.getByRole("dialog", {
      name: "Disagreed Items: Relevance",
    });
    expect(popover).toHaveAttribute(
      "id",
      trigger.getAttribute("aria-controls"),
    );
    expect(popover).toHaveAttribute(
      "aria-labelledby",
      "disagreement-popover-title",
    );

    // Displays truncated short IDs (8 chars) instead of full 36-char UUIDs
    expect(screen.getByText("Item #3fa85f64")).toBeInTheDocument();
    expect(screen.getByText("Item #7bc12d34")).toBeInTheDocument();
    expect(screen.getByText("Item #9ef56a78")).toBeInTheDocument();
    expect(
      screen.queryByText("Item #3fa85f64-5717-4562-b3fc-2c963f66af00"),
    ).not.toBeInTheDocument();
  });

  it("navigates to workspace with mode=review when the viewer can view submissions", async () => {
    const user = userEvent.setup();
    render(<QueueAgreementTab queueId="queue-1" canViewSubmissions />);

    const trigger = screen.getByRole("button", {
      name: "25 disagreements for Relevance",
    });
    await user.click(trigger);

    const itemLink = screen.getByText("Item #3fa85f64");
    await user.click(itemLink);

    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/annotations/queues/queue-1/annotate?itemId=3fa85f64-5717-4562-b3fc-2c963f66af00&mode=review",
    );
  });

  it("navigates to workspace with mode=annotate when the viewer cannot view submissions", async () => {
    const user = userEvent.setup();
    render(<QueueAgreementTab queueId="queue-1" canViewSubmissions={false} />);

    const trigger = screen.getByRole("button", {
      name: "25 disagreements for Relevance",
    });
    await user.click(trigger);

    const itemLink = screen.getByText("Item #3fa85f64");
    await user.click(itemLink);

    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/annotations/queues/queue-1/annotate?itemId=3fa85f64-5717-4562-b3fc-2c963f66af00&mode=annotate",
    );
  });

  it("displays '+ N more disagreements' when count exceeds returned items, and hides it when all items are shown", async () => {
    const user = userEvent.setup();
    render(<QueueAgreementTab queueId="queue-1" />);

    // Label 1 has 25 disagreements with 3 items returned -> "+ 22 more disagreements"
    const triggerLabel1 = screen.getByRole("button", {
      name: "25 disagreements for Relevance",
    });
    await user.click(triggerLabel1);

    expect(screen.getByText("+ 22 more disagreements")).toBeInTheDocument();

    // Close popover with Escape
    await user.keyboard("{Escape}");

    // Open Label 3 (2 disagreements with 2 items returned -> no overflow text)
    const triggerLabel3 = screen.getByRole("button", {
      name: "2 disagreements for Grammar",
    });
    await user.click(triggerLabel3);

    expect(screen.getByText("Disagreed Items: Grammar")).toBeInTheDocument();
    expect(screen.queryByText(/more disagreements/)).not.toBeInTheDocument();
  });

  it("derives popover items from fresh live data when agreement query updates", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<QueueAgreementTab queueId="queue-1" />);

    // Open popover for Label 1
    const trigger = screen.getByRole("button", {
      name: "25 disagreements for Relevance",
    });
    await user.click(trigger);

    expect(screen.getByText("Item #3fa85f64")).toBeInTheDocument();

    // Agreement data updates in background on window focus
    mocks.useQueueAgreement.mockReturnValue({
      data: {
        ...mockAgreementData,
        labels: {
          ...mockAgreementData.labels,
          "label-1": {
            ...mockAgreementData.labels["label-1"],
            disagreement_items: ["99999999-5717-4562-b3fc-2c963f66af99"],
          },
        },
      },
      isLoading: false,
    });

    rerender(<QueueAgreementTab queueId="queue-1" />);

    // Rerender reflects the new item ID immediately from live data
    expect(screen.getByText("Item #99999999")).toBeInTheDocument();
    expect(screen.queryByText("Item #3fa85f64")).not.toBeInTheDocument();
  });

  it.each(["zero", "removed"])(
    "closes when the selected label is %s and focuses surviving results",
    async (change) => {
      const user = userEvent.setup();
      const { rerender } = render(<QueueAgreementTab queueId="queue-1" />);
      await user.click(
        screen.getByRole("button", { name: "25 disagreements for Relevance" }),
      );
      const labels = { ...mockAgreementData.labels };
      if (change === "removed") delete labels["label-1"];
      else
        labels["label-1"] = {
          ...labels["label-1"],
          disagreement_count: 0,
          disagreement_items: [],
        };
      mocks.useQueueAgreement.mockReturnValue({
        data: { ...mockAgreementData, labels },
        isLoading: false,
      });
      rerender(<QueueAgreementTab queueId="queue-1" />);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(
        screen.getByRole("region", { name: "Agreement results" }),
      ).toHaveFocus();
      mocks.useQueueAgreement.mockReturnValue({
        data: mockAgreementData,
        isLoading: false,
      });
      rerender(<QueueAgreementTab queueId="queue-1" />);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    },
  );

  it("does not carry an open selection into another queue", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<QueueAgreementTab queueId="queue-1" />);
    await user.click(
      screen.getByRole("button", { name: "25 disagreements for Relevance" }),
    );
    rerender(<QueueAgreementTab queueId="queue-2" />);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("opens by keyboard, restores focus on Escape and opens the exact item on Enter", async () => {
    const user = userEvent.setup();
    render(<QueueAgreementTab queueId="queue-1" canViewSubmissions />);
    const trigger = screen.getByRole("button", {
      name: "25 disagreements for Relevance",
    });
    trigger.focus();
    await user.keyboard("{Enter}");
    await user.tab();
    expect(
      screen.getByRole("button", { name: "Item #3fa85f64" }),
    ).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(trigger).toHaveFocus();
    await user.keyboard("{Enter}");
    await user.tab();
    await user.keyboard("{Enter}");
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/annotations/queues/queue-1/annotate?itemId=3fa85f64-5717-4562-b3fc-2c963f66af00&mode=review",
    );
  });

  it("keeps the full long label in the cell and popup accessible name and title", async () => {
    const labelName = "LongUnbrokenDisagreementLabel".repeat(6);
    mocks.useQueueAgreement.mockReturnValue({
      data: {
        ...mockAgreementData,
        labels: {
          "label-1": {
            ...mockAgreementData.labels["label-1"],
            label_name: labelName,
          },
        },
      },
      isLoading: false,
    });
    const user = userEvent.setup();
    render(<QueueAgreementTab queueId="queue-1" />);
    expect(screen.getByRole("cell", { name: labelName })).toHaveAttribute(
      "title",
      labelName,
    );
    await user.click(
      screen.getByRole("button", { name: `25 disagreements for ${labelName}` }),
    );
    expect(
      screen.getByRole("dialog", { name: `Disagreed Items: ${labelName}` }),
    ).toBeVisible();
    expect(screen.getByText(`Disagreed Items: ${labelName}`)).toHaveAttribute(
      "title",
      labelName,
    );
  });
});

function mockAgreement(overrides = {}) {
  mocks.useQueueAgreement.mockReturnValue({
    data: {
      overall_agreement: 0.85,
      labels: {},
      annotator_pairs: [],
      judge_vs_human: null,
      ...overrides,
    },
    isLoading: false,
  });
}

describe("QueueAgreementTab — judge vs human section", () => {
  const rerunNotice =
    "Earlier results aren't included; re-run the evaluator on these items to compare them.";
  const linkedQueue = { custom_eval_config: "cfg-1", status: "in_progress" };

  test.each([3, 0])(
    "shows the evaluator re-run notice for missing judge data with %i comparable pairs",
    (n) => {
      mockAgreement({
        judge_vs_human: {
          evaluator_name: "Review evaluator",
          accuracy: n ? 2 / 3 : null,
          n,
          excluded: { missing_judge: 2 },
          labels: {},
        },
      });

      render(<QueueAgreementTab queueId="q-1" queue={linkedQueue} />);

      expect(screen.getByText("missing judge: 2")).toBeInTheDocument();
      expect(screen.getByText(rerunNotice)).toBeVisible();
    },
  );

  test.each([
    ["only human data is missing", { missing_human: 2, missing_judge: 0 }],
    ["no exclusions are reported", {}],
  ])(
    "omits the re-run notice with zero comparable pairs when %s",
    (_, excluded) => {
      mockAgreement({
        judge_vs_human: {
          evaluator_name: "Review evaluator",
          accuracy: null,
          n: 0,
          excluded,
          labels: {},
        },
      });

      render(<QueueAgreementTab queueId="q-1" queue={linkedQueue} />);

      expect(screen.getByText("Evaluator: Review evaluator")).toBeInTheDocument();
      expect(screen.queryByText(rerunNotice)).not.toBeInTheDocument();
    },
  );

  test("omits the re-run notice when an unlinked queue still has a judge report", () => {
    mockAgreement({
      judge_vs_human: {
        evaluator_name: "Review evaluator",
        accuracy: null,
        n: 0,
        excluded: { missing_judge: 2 },
        labels: {},
      },
    });

    render(
      <QueueAgreementTab queueId="q-1" queue={{ custom_eval_config: null }} />,
    );

    expect(screen.queryByText(rerunNotice)).not.toBeInTheDocument();
  });

  test.each([0.25, 0.65, 0.85, null])(
    "keeps judge per-label values neutral at %s agreement",
    (value) => {
      mockAgreement({
        labels: {
          human: {
            label_name: "Human label",
            label_type: "categorical",
            agreement_pct: value,
          },
        },
        judge_vs_human: {
          evaluator_name: "Review evaluator",
          overall_agreement: value,
          total_comparisons: 2,
          labels: {
            judge: {
              label_name: "Judge label",
              label_type: "categorical",
              judge_human_agreement: value,
              total_comparisons: 2,
            },
          },
        },
      });
      render(
        <>
          <Typography color="text.secondary">Neutral reference</Typography>
          <QueueAgreementTab queueId="q-1" />
        </>,
      );
      const neutral = getComputedStyle(
        screen.getByText("Neutral reference"),
      ).color;
      const text = value === null ? "N/A" : `${(value * 100).toFixed(1)}%`;
      const judgeRow = screen.getByRole("row", { name: /Judge label/ });
      expect(getComputedStyle(within(judgeRow).getByText(text)).color).toBe(
        neutral,
      );
    },
  );

  test.each([
    [0.85, "success.main"],
    [0.65, "warning.main"],
    [0.25, "error.main"],
    [null, "text.secondary"],
  ])(
    "keeps human-human per-label values on the %s threshold color",
    (value, color) => {
      mockAgreement({
        labels: {
          human: {
            label_name: "Human label",
            label_type: "categorical",
            agreement_pct: value,
          },
        },
      });
      render(
        <>
          <Typography color={color}>Threshold reference</Typography>
          <QueueAgreementTab queueId="q-1" />
        </>,
      );
      const expected = getComputedStyle(
        screen.getByText("Threshold reference"),
      ).color;
      const text = value === null ? "N/A" : `${(value * 100).toFixed(1)}%`;
      const row = screen.getByRole("row", { name: /Human label/ });
      expect(getComputedStyle(within(row).getByText(text)).color).toBe(
        expected,
      );
    },
  );

  test("shows empty-state prompt when no evaluator is linked", () => {
    mockAgreement();

    render(<QueueAgreementTab queueId="q-1" />);

    expect(screen.getByText("Judge vs Human Agreement")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Link an evaluator to this queue to compare judge scores against human labels.",
      ),
    ).toBeInTheDocument();
  });

  test("explains item eligibility without requiring queue completion", () => {
    mockAgreement();

    render(
      <QueueAgreementTab
        queueId="q-1"
        queue={{ custom_eval_config: "cfg-1", status: "in_progress" }}
      />,
    );

    expect(
      screen.getByText(
        "Only completed items with both judge scores and human labels can be compared. The queue can stay active.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(rerunNotice)).not.toBeInTheDocument();
  });

  test("prompts no comparable data when evaluator is linked and queue is completed", () => {
    mockAgreement();

    render(
      <QueueAgreementTab
        queueId="q-1"
        queue={{ custom_eval_config: "cfg-1", status: "completed" }}
      />,
    );

    expect(
      screen.getByText(
        "Only completed items with both judge scores and human labels can be compared. The queue can stay active.",
      ),
    ).toBeInTheDocument();
  });

  test("renders judge-vs-human overall agreement when data is present", () => {
    mockAgreement({
      judge_vs_human: {
        evaluator_name: "Safety Eval v2",
        overall_agreement: 0.72,
        total_comparisons: 45,
        labels: {},
      },
    });

    render(<QueueAgreementTab queueId="q-1" />);

    // The evaluator name is prefixed with "Evaluator: " in the Typography.
    expect(screen.getByText("Evaluator: Safety Eval v2")).toBeInTheDocument();
    // 72.0% appears as the Judge-Human Overall Agreement in <h2>.
    expect(screen.getByText("72.0%")).toBeInTheDocument();
  });

  test("renders per-label agreement rows", () => {
    mockAgreement({
      judge_vs_human: {
        evaluator_name: "Safety Eval v2",
        overall_agreement: 0.67,
        total_comparisons: 30,
        labels: {
          "label-1": {
            label_name: "PII Leak",
            label_type: "categorical",
            judge_human_agreement: 0.68,
            total_comparisons: 20,
          },
          "label-2": {
            label_name: "Safe",
            label_type: "categorical",
            judge_human_agreement: 0.85,
            total_comparisons: 10,
          },
        },
      },
    });

    render(<QueueAgreementTab queueId="q-1" />);

    // Labels should appear in the table.
    expect(screen.getByText("PII Leak")).toBeInTheDocument();
    expect(screen.getByText("Safe")).toBeInTheDocument();
    // Agreement percentages (overall_agreement is 0.85 -> "85.0%" in
    // Overall card, and label-2 has 0.85 -> "85.0%" in the per-label
    // table — so "85.0%" appears twice and "68.0%" once).
    expect(screen.getByText("68.0%")).toBeInTheDocument();
    expect(screen.getAllByText("85.0%").length).toBe(2);
  });

  test("shows N/A when overall agreement is null", () => {
    mockAgreement({
      judge_vs_human: {
        evaluator_name: "Score Eval",
        overall_agreement: null,
        total_comparisons: 0,
        labels: {},
      },
    });

    render(<QueueAgreementTab queueId="q-1" />);

    expect(screen.getByText("N/A")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Not enough overlapping items with both judge scores and human labels to calculate agreement",
      ),
    ).toBeInTheDocument();
  });

  test("shows N/A for label agreement when null", () => {
    mockAgreement({
      judge_vs_human: {
        evaluator_name: "Safety Eval",
        overall_agreement: null,
        total_comparisons: 0,
        labels: {
          "label-1": {
            label_name: "Toxicity",
            label_type: "categorical",
            judge_human_agreement: null,
            total_comparisons: 0,
          },
        },
      },
    });

    render(<QueueAgreementTab queueId="q-1" />);

    // The label name appears, but the agreement percentage shows N/A.
    expect(screen.getByText("Toxicity")).toBeInTheDocument();
    // "N/A" appears twice: once for overall and once for the label.
    const naElements = screen.getAllByText("N/A");
    expect(naElements.length).toBe(2);
  });

  test("does not render per-label table when labels are empty", () => {
    mockAgreement({
      judge_vs_human: {
        evaluator_name: "Safety Eval",
        overall_agreement: 0.5,
        total_comparisons: 10,
        labels: {},
      },
    });

    render(<QueueAgreementTab queueId="q-1" />);

    // The evaluator name is prefixed with "Evaluator: ".
    expect(screen.getByText("Evaluator: Safety Eval")).toBeInTheDocument();
    // Per-Label table headers should not appear.
    expect(screen.queryByText("PII Leak")).not.toBeInTheDocument();
  });
});
