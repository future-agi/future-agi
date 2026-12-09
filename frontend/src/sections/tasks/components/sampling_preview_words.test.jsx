import React from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import axios from "src/utils/axios";
import SamplingPolicyEditor from "./SamplingPolicyEditor";
import SavedTaskSelection from "./sampling_selection_summary";
import { defaultSamplingPolicy } from "./samplingPolicyForm";
import { NewTaskValidationSchema } from "../schema";
import { samplingPreviewSummary } from "./samplingPreviewSummary";
import { compactSamplingPreview } from "./simpleSamplingPolicy";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: { project: { samplingPreview: () => "/sample-preview/" } },
}));

const SERVER_NOTE =
  "Eligible units are counted once in their first matching stratum. Missing IDs follow the policy. Closed samples freeze when the task first reconciles; this preview is not a reservation.";

const policyFor = (overrides = {}) => ({
  ...defaultSamplingPolicy(),
  sampling_unit: "session",
  default: { target_n: 2 },
  ...overrides,
});
const cell = (eligible, selected, rows) => ({
  eligible_units: eligible,
  selected_units: selected,
  selected_rows: rows,
});
const response = (strata, extra = {}) => ({
  data: {
    result: {
      strata,
      evaluator_count: 1,
      expected_evaluations: 1,
      population_note: SERVER_NOTE,
      ...extra,
    },
  },
});

function Harness({ policy }) {
  const form = useForm({
    defaultValues: {
      name: "cohort",
      project: "project-id",
      samplingPolicy: policy,
      evalsDetails: [{ id: "eval" }],
      samplingRate: 50,
      spansLimit: 100,
      rowType: "spans",
      runType: policy.mode === "live" ? "continuous" : "historical",
      datePreset: "Custom",
      filters: [],
      startDate: "2026-10-01T00:00:00.000Z",
      endDate: "2026-10-02T00:00:00.000Z",
    },
    resolver: zodResolver(NewTaskValidationSchema()),
  });
  return (
    <SamplingPolicyEditor control={form.control} getValues={form.getValues} />
  );
}
Harness.propTypes = { policy: PropTypes.object.isRequired };

const preview = async (policy, answer) => {
  axios.post.mockResolvedValueOnce(answer);
  render(<Harness policy={policy} />);
  await userEvent.click(screen.getByRole("button", { name: "Preview sample" }));
  await screen.findByLabelText("Sampling preview summary");
};

beforeEach(() => vi.clearAllMocks());
afterEach(() => vi.useRealTimers());

describe("preview counts use singular and plural words", () => {
  it("says 1 conversation and 1 span, 35 spans for larger counts", () => {
    const policy = policyFor();
    expect(
      compactSamplingPreview({ strata: [cell(4, 1, 1)] }, policy, "spans"),
    ).toBe("1 conversation · 1 span evaluated");
    expect(
      compactSamplingPreview({ strata: [cell(40, 3, 35)] }, policy, "spans"),
    ).toBe("3 conversations · 35 spans evaluated");
  });
  it("says 1 evaluator and 1 run in the work line", () => {
    const text = samplingPreviewSummary(
      { strata: [cell(1, 1, 1)], evaluator_count: 1 },
      policyFor(),
      "spans",
    );
    expect(text).toBe(
      "Preview: 1 of 1 conversation; 1 span × 1 evaluator = 1 run",
    );
  });
  it("says across 1 evaluator in the expected runs line", async () => {
    await preview(policyFor(), response([cell(4, 1, 1)]));
    await userEvent.click(screen.getByText("Evaluation work"));
    expect(
      screen.getByText("Expected evaluation runs: 1 across 1 evaluator."),
    ).toBeVisible();
  });
});

describe("one name for the picked group", () => {
  it.each([
    ["session", "conversations"],
    ["user", "users"],
    ["trace", "traces"],
  ])("calls %s groups %s in the preview line", (unit, name) => {
    const text = samplingPreviewSummary(
      { strata: [cell(5, 2, 4)], evaluator_count: 2 },
      policyFor({ sampling_unit: unit }),
      "spans",
    );
    expect(text).toContain(`of 5 ${name};`);
    expect(text).not.toMatch(/sessions/);
  });
});

describe("evaluation work help", () => {
  it("explains the counting in plain words and drops the server jargon", async () => {
    await preview(policyFor(), response([cell(4, 1, 1)]));
    await userEvent.click(screen.getByText("Evaluation work"));
    const help = screen.getByTestId("sampling-work-help");
    expect(help).toHaveTextContent(
      "Each conversation is counted once, in the first group it matches.",
    );
    expect(help).toHaveTextContent(
      "Spans without a conversation ID are left out.",
    );
    expect(help).toHaveTextContent(
      "Once the task first runs, the sample stays fixed.",
    );
    expect(document.body).not.toHaveTextContent(/stratum|reconciles/);
  });
  it("says spans without an ID are counted one by one when the policy falls back", async () => {
    await preview(policyFor({ missing_id: "row" }), response([cell(4, 1, 1)]));
    await userEvent.click(screen.getByText("Evaluation work"));
    expect(screen.getByTestId("sampling-work-help")).toHaveTextContent(
      "Spans without a conversation ID are counted one by one.",
    );
  });
  it("leaves out the fixed-sample sentence for a live policy", async () => {
    await preview(
      policyFor({
        mode: "live",
        window: { start: "2026-10-01T00:00:00Z", end: null },
        default: { rate: 50 },
      }),
      response([cell(4, 1, 1)]),
    );
    await userEvent.click(screen.getByText("Evaluation work"));
    expect(screen.getByTestId("sampling-work-help")).not.toHaveTextContent(
      "stays fixed",
    );
  });
});

describe("empty window guidance", () => {
  it("says nothing matched and widens the window with one button", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-10-22T12:00:00Z"));
    await preview(
      policyFor({
        window: { start: "2026-10-21T12:00:00Z", end: "2026-10-22T12:00:00Z" },
      }),
      response([cell(0, 0, 0)]),
    );
    expect(screen.getByTestId("sampling-empty-window")).toHaveTextContent(
      "No conversations in this time window. Try a wider one.",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Use the last 30 days" }),
    );
    expect(screen.getByLabelText("UTC window start")).toHaveValue(
      "2026-09-22T12:00",
    );
    expect(screen.getByLabelText("UTC window end")).toHaveValue(
      "2026-10-22T12:00",
    );
    expect(
      screen.queryByTestId("sampling-empty-window"),
    ).not.toBeInTheDocument();
  });
  it("stays quiet when conversations exist but none were picked", async () => {
    await preview(policyFor(), response([cell(20, 0, 0)]));
    expect(
      screen.queryByTestId("sampling-empty-window"),
    ).not.toBeInTheDocument();
  });
  it("gives no widen button for a live policy", async () => {
    await preview(
      policyFor({
        mode: "live",
        window: { start: "2026-10-01T00:00:00Z", end: null },
        default: { rate: 50 },
      }),
      response([cell(0, 0, 0)]),
    );
    expect(screen.getByTestId("sampling-empty-window")).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Use the last 30 days" }),
    ).not.toBeInTheDocument();
  });
});

describe("one time zone", () => {
  it("shows the window summary in UTC, like the inputs", () => {
    render(
      <SavedTaskSelection
        task={{
          sampling_policy: policyFor({
            window: {
              start: "2026-10-01T12:34:56Z",
              end: "2026-10-02T12:34:56Z",
            },
          }),
          row_type: "spans",
          run_type: "historical",
          sampling_rate: 50,
          spans_limit: 100,
        }}
      />,
    );
    const box = screen.getByLabelText("Saved data selection");
    expect(box).toHaveTextContent("(UTC)");
    expect(box).not.toHaveTextContent("local time");
    expect(box).toHaveTextContent(/Oct 1, 2026.*12:34/);
  });
});
