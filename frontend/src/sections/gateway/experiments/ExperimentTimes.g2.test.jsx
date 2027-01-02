import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import ExperimentDetailSection from "./ExperimentDetailSection";
import SideBySideViewer from "./SideBySideViewer";

const CREATED = new Date(2026, 10, 20, 10, 0, 0);
const RESULT = {
  id: "res-1",
  request_id: "req-abcdefghijklmnop",
  created_at: CREATED.toISOString(),
  source_latency_ms: 10,
  shadow_latency_ms: 12,
  source_status_code: 200,
  shadow_status_code: 200,
  source_response: "a",
  shadow_response: "b",
};
const EXPERIMENT = {
  id: "exp-1",
  name: "Shadow gpt-5",
  description: "",
  status: "running",
  source_model: "gpt-4o",
  shadow_model: "gpt-5",
  created_at: CREATED.toISOString(),
};

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("./hooks/useExperiments", () => {
  const mutation = () => ({ mutate: vi.fn(), isPending: false });
  return {
    useExperimentDetail: () => ({
      data: EXPERIMENT,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    }),
    useExperimentStats: () => ({ data: {}, isLoading: false }),
    useShadowResults: () => ({
      data: { results: [RESULT], count: 1 },
      isLoading: false,
    }),
    usePauseExperiment: mutation,
    useResumeExperiment: mutation,
    useCompleteExperiment: mutation,
    useDeleteExperiment: mutation,
  };
});

const NOW = new Date(2026, 11, 20, 12, 0, 0);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  vi.clearAllMocks();
});

afterEach(() => vi.useRealTimers());

const timeFor = (root) =>
  [...root.querySelectorAll("time")].find(
    (t) => t.getAttribute("dateTime") === CREATED.toISOString(),
  );

describe("Experiment times (G2)", () => {
  it("SideBySideViewer header shows created_at as a ruled <time> with a full title", () => {
    const { container } = render(
      <SideBySideViewer
        result={RESULT}
        sourceModel="gpt-4o"
        shadowModel="gpt-5"
      />,
    );
    const t = timeFor(container);
    expect(t).toBeTruthy();
    expect(t).toHaveTextContent("Nov 20, 10:00 AM");
    expect(t.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:00 AM/);
  });

  it("the Results tab rows and the Configuration tab 'Created' use <time>", async () => {
    const user = userEvent.setup();
    const { container } = render(
      <ExperimentDetailSection experimentId="exp-1" onBack={vi.fn()} />,
    );
    await user.click(screen.getByRole("tab", { name: "Results" }));
    expect(timeFor(container)).toBeTruthy();
    expect(container.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T/);
    await user.click(screen.getByRole("tab", { name: "Configuration" }));
    const created = within(container).getByText("Created");
    const t = timeFor(created.closest("div").parentElement);
    expect(t).toBeTruthy();
    expect(t).toHaveTextContent("Nov 20, 10:00 AM");
  });
});
