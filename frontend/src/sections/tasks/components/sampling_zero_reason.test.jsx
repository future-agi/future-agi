import React from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import axios from "src/utils/axios";
import SamplingPolicyEditor from "./SamplingPolicyEditor";
import { defaultSamplingPolicy } from "./samplingPolicyForm";
import { NewTaskValidationSchema } from "../schema";
import { samplingZeroReason } from "./samplingPreviewSummary";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: { project: { samplingPreview: () => "/sample-preview/" } },
}));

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

const preview = async (policy, strata) => {
  axios.post.mockResolvedValueOnce({
    data: {
      result: { strata, evaluator_count: 1, expected_evaluations: 0 },
    },
  });
  render(<Harness policy={policy} />);
  await userEvent.click(screen.getByRole("button", { name: "Preview sample" }));
  await screen.findByLabelText("Sampling preview summary");
};

beforeEach(() => vi.clearAllMocks());

describe("a sample preview that picks nothing says why", () => {
  it("explains a 0 result when rows match but none carry a group ID", async () => {
    await preview(policyFor(), [cell(0, 0, 0)]);
    const reason = screen.getByTestId("sampling-zero-reason");
    expect(reason).toHaveTextContent(
      "Spans without a conversation ID are left out, so rows can match while none count here.",
    );
    expect(reason).toHaveTextContent("this sample uses the window shown above");
  });

  it("explains a 0 result when groups exist but none were picked", async () => {
    await preview(policyFor(), [cell(20, 0, 0)]);
    expect(screen.getByTestId("sampling-zero-reason")).toHaveTextContent(
      "Found 20 conversations in this window, but none were picked.",
    );
  });

  it("stays quiet when the counts are missing, beside Unavailable", async () => {
    await preview(policyFor(), [{ eligible_units: 2, selected_rows: 7 }]);
    expect(screen.getByLabelText("Sampling preview summary")).toHaveTextContent(
      "Unavailable",
    );
    expect(
      screen.queryByTestId("sampling-zero-reason"),
    ).not.toBeInTheDocument();
  });

  it("stays quiet once something is picked", async () => {
    await preview(policyFor(), [cell(20, 2, 7)]);
    expect(
      screen.queryByTestId("sampling-zero-reason"),
    ).not.toBeInTheDocument();
    expect(
      samplingZeroReason({ strata: [cell(5, 1, 1)] }, policyFor(), "spans"),
    ).toBeNull();
  });

  it("uses plain words for the estimate note", async () => {
    await preview(policyFor(), [cell(20, 2, 7)]);
    expect(
      screen.getByText(
        "These counts are an estimate. The task picks its sample when it first runs, so the picked groups can differ.",
      ),
    ).toBeVisible();
    expect(document.body).not.toHaveTextContent(
      /reservation|Membership freezes|executed results|bounded by/,
    );
  });
});
