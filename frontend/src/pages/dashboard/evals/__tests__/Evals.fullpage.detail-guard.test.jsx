/* eslint-disable react/prop-types -- stand-ins take the real components' props */
// The real EvalDetailPage: its "Evals List" breadcrumb asks before unsaved
// changes are lost, and goes straight to the list when there are none.
import React from "react";
import { Route, Routes, useLocation } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  data: {
    id: "eval-1",
    name: "Tone check",
    owner: "user",
    eval_type: "llm",
    instructions: "Check {{input}}",
    output_type: "pass_fail",
    pass_threshold: 0.5,
    current_version: "V1",
    has_unsaved_changes: false,
    description: "",
    tags: [],
    config: { model: "turing_large" },
  },
  versions: { versions: [] },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", async (original) => ({
  ...(await original()),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useFeatureDenied: () => false,
}));
vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => false,
}));
vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useEvalDetail: () => ({ data: mocks.data }),
  useUpdateEval: () => ({ mutateAsync: vi.fn() }),
  useDuplicateEval: () => ({}),
}));
vi.mock("src/sections/evals/hooks/useEvalVersions", () => ({
  useCreateEvalVersion: () => ({ mutateAsync: vi.fn() }),
  useEvalVersions: () => ({ data: mocks.versions }),
}));
vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCompositeDetail: () => ({}),
  useUpdateCompositeEval: () => ({}),
}));
vi.mock("src/utils/axios", () => ({ default: {}, endpoints: {} }));
vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [] }),
  decisionModelsQueryKey: ["eval-decision-models"],
}));
vi.mock("src/components/custom-model-dropdown/KeysDrawer", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/page-header", () => ({
  default: ({ title }) => <h1>{title}</h1>,
}));
vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel }) => leftPanel,
}));
vi.mock("src/sections/evals/components/EvalsListView", () => ({
  default: () => <div data-testid="evals-list-view" />,
}));
vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: ({ messages, onMessagesChange }) => (
    <textarea
      aria-label="Instructions"
      value={messages[0]?.content || ""}
      onChange={(e) =>
        onMessagesChange([{ ...messages[0], content: e.target.value }])
      }
    />
  ),
}));
vi.mock("src/sections/evals/components/InstructionEditor", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/TestPlayground", () => ({
  default: React.forwardRef(function StubTestPlayground() {
    return null;
  }),
}));
vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/CompositeDetailPanel", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/EvalFeedbackTab", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/EvalGroundTruthTab", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/EvalUsageTab", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/BulkDeleteDialog", () => ({
  default: () => null,
}));

import EvalDetail from "../EvalDetail";
import Evals from "../Evals";

function LocationProbe() {
  return <div data-testid="current-path">{useLocation().pathname}</div>;
}

const currentPath = () => screen.getByTestId("current-path").textContent;

const openDetail = async () => {
  window.history.replaceState({}, "", "/dashboard/evaluations/eval-1");
  render(
    <>
      <LocationProbe />
      <Routes>
        <Route path="/dashboard/evaluations" element={<Evals />}>
          <Route index element={null} />
          <Route path=":evalId" element={<EvalDetail />} />
        </Route>
      </Routes>
    </>,
  );
  const instructions = await screen.findByLabelText("Instructions");
  await waitFor(() => expect(instructions).toHaveValue("Check {{input}}"));
  return instructions;
};

describe("Evals full-page unsaved-changes guard with the real EvalDetailPage", () => {
  beforeEach(() => {
    window.history.replaceState({}, "", "/");
  });

  it("goes straight back to the list when nothing was changed", async () => {
    await openDetail();
    expect(screen.queryByTestId("evals-list-view")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("Evals List"));

    expect(await screen.findByTestId("evals-list-view")).toBeInTheDocument();
    expect(currentPath()).toBe("/dashboard/evaluations");
    expect(
      screen.queryByText("Discard unsaved changes?"),
    ).not.toBeInTheDocument();
  });

  it("asks before leaving once the instructions were changed", async () => {
    const instructions = await openDetail();
    // The page ignores edits until its first load of the form has settled.
    await new Promise((resolve) => setTimeout(resolve, 120));
    fireEvent.change(instructions, { target: { value: "Check {{output}}" } });
    await screen.findByTestId("unsaved-changes-badge");

    fireEvent.click(screen.getByText("Evals List"));

    expect(
      await screen.findByText("Discard unsaved changes?"),
    ).toBeInTheDocument();
    expect(currentPath()).toBe("/dashboard/evaluations/eval-1");

    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(await screen.findByTestId("evals-list-view")).toBeInTheDocument();
    expect(currentPath()).toBe("/dashboard/evaluations");
  });
});
