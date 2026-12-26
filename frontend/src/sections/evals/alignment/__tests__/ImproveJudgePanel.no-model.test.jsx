import React from "react";
import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import ImproveJudgePanel from "../ImproveJudgePanel";

// Improve runs on the workspace's own model. When the judge has none, the
// server answers with one sentence that names where to add one, and the panel
// shows it next to the controls instead of failing silently.
const NO_MODEL =
  "Add an API key for this judge's model under Settings > AI Providers, then try again.";
// A plain function, not vi.fn: the spy would track the rejection as unhandled.
const mocks = vi.hoisted(() => ({
  improve: async () => {
    throw {
      result:
        "Add an API key for this judge's model under Settings > AI Providers, then try again.",
    };
  },
}));
vi.mock("../alignmentApi", () => ({
  editableCopyOf: vi.fn(),
  useCustomPrices: () => ({ customPrices: null, refresh: vi.fn() }),
  useImprove: () => ({ mutateAsync: mocks.improve, isPending: false }),
  useRefreshAgreement: () => vi.fn(),
}));
vi.mock("src/sections/evals/hooks/useEvalVersions", () => ({
  useEvalVersions: (id) => ({
    data: { template_id: id, versions: [], total: 0 },
  }),
}));
vi.mock("notistack", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: { develop: { eval: { createEvalVersion: () => "/v/" } } },
}));

const report = {
  n: 6,
  judge_model: "gpt-4o-mini",
  source_key:
    "20000000-0000-4000-8000-000000000001:30000000-0000-4000-8000-000000000001",
  labelled_rows: [],
};

const renderPanel = () =>
  render(
    <ImproveJudgePanel
      templateId="10000000-0000-4000-8000-000000000001"
      templateName="Correctness"
      mode="improve"
      report={report}
    />,
  );

describe("ImproveJudgePanel with no model configured", () => {
  it("shows the Improve controls", () => {
    renderPanel();
    expect(screen.getByTestId("w7-draft")).toBeInTheDocument();
    expect(screen.getByLabelText("Draft share %")).toBeInTheDocument();
    expect(screen.getByLabelText("Seed")).toBeInTheDocument();
  });

  it("shows the server's sentence naming where to add a model", async () => {
    renderPanel();
    fireEvent.change(screen.getByLabelText("Draft share %"), {
      target: { value: "50" },
    });
    fireEvent.change(screen.getByLabelText("Seed"), {
      target: { value: "seed-1" },
    });
    fireEvent.click(screen.getByTestId("w7-draft"));
    await act(async () => {
      fireEvent.click(screen.getByTestId("w7-draft-go"));
    });
    expect(screen.getByTestId("w7-improve-error")).toHaveTextContent(NO_MODEL);
  });
});
