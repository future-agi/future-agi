import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import PlanFactRows from "../PlanFactRows";

const axiosPost = vi.fn();
// Keep the module's other exports (endpoints): the run API's import chain
// reads them.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: (...args) => axiosPost(...args),
      get: vi.fn(),
      patch: vi.fn(),
      delete: vi.fn(),
    },
  };
});

// PlanFactRows also offers suggested evaluations; this file tests only the persona row.
vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
}));
vi.mock("src/api/simulate-environments/environments", () => ({
  useAddSuggestedEvaluation: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("../../evals/AddEvaluationDrawer", () => ({ default: () => null }));

const { runHarnessEnvironment } = await import(
  "src/api/simulate-environments/harnessEnvironments"
);

describe("Run plan saved persona picker and API payload", () => {
  beforeEach(() => {
    axiosPost.mockReset();
    axiosPost.mockResolvedValue({ data: { job_id: "job-1" } });
  });

  it("renders compatible saved personas in PlanFactRows and invokes onChange", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <PlanFactRows
          persona={{
            value: "",
            options: [
              {
                id: "persona-valencia-1",
                name: "V08 Valencia",
                languages: ["Spanish"],
              },
            ],
            onChange,
          }}
        />
      </QueryClientProvider>,
    );

    const select = screen.getByLabelText("Persona");
    await user.click(select);
    await user.click(
      await screen.findByRole("option", { name: "V08 Valencia (Spanish)" }),
    );
    expect(onChange).toHaveBeenCalledWith("persona-valencia-1");
  });

  it("sends persona_id in POST /simulate/api/harness-environments/{id}/run/ only when chosen", async () => {
    await runHarnessEnvironment(
      "env-banking",
      ["s1"],
      1,
      "idem-1",
      null,
      null,
      null,
      null,
      null,
      null,
      "persona-valencia-1",
    );
    expect(axiosPost).toHaveBeenLastCalledWith(
      "/simulate/api/harness-environments/env-banking/run/",
      {
        scenario_ids: ["s1"],
        trials: 1,
        persona_id: "persona-valencia-1",
      },
      { headers: { "Idempotency-Key": "idem-1" } },
    );

    await runHarnessEnvironment("env-banking", ["s1"], 1, "idem-2");
    expect(axiosPost).toHaveBeenLastCalledWith(
      "/simulate/api/harness-environments/env-banking/run/",
      {
        scenario_ids: ["s1"],
        trials: 1,
      },
      { headers: { "Idempotency-Key": "idem-2" } },
    );
  });
});
