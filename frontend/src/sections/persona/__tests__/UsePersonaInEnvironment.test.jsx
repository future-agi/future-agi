import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
import { ENVIRONMENTS_HEADER } from "src/sections/simulate/environments/environmentOptions";

const navigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => navigate,
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

const listHarnessEnvironments = vi.fn();
vi.mock(
  "src/api/simulate-environments/harnessEnvironments",
  async (importOriginal) => {
    const actual = await importOriginal();
    return {
      ...actual,
      listHarnessEnvironments: (...args) => listHarnessEnvironments(...args),
    };
  },
);

const SPANISH_CHAT_PERSONA = {
  id: "persona-valencia-1",
  name: "V08 Valencia",
  description: "Spanish banking customer",
  simulationType: "text",
  gender: "female",
  ageGroup: "25-32",
  location: "Spain",
  languages: ["Spanish"],
  isDefault: false,
  updatedAt: "2026-12-12T10:00:00Z",
};

vi.mock("src/api/persona/persona", () => ({
  useGetPersonasPaginated: () => ({
    data: { results: [SPANISH_CHAT_PERSONA], count: 1 },
    isLoading: false,
    isFetching: false,
  }),
  useBulkDeletePersonas: () => ({ mutate: vi.fn(), isPending: false }),
}));

const { default: PersonaListView } = await import("../PersonaListView");

const renderList = (ui) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      {ui}
    </QueryClientProvider>,
  );

describe("Saved persona Use in environment flow", () => {
  beforeEach(() => {
    navigate.mockReset();
    listHarnessEnvironments.mockReset();
    listHarnessEnvironments.mockResolvedValue({
      results: [
        {
          job_id: "env-banking",
          name: "Banking",
          agent_name: "Banking Bot",
          scenarios_count: 8,
        },
      ],
    });
  });

  it("offers Use in environment on saved personas and navigates to the run plan with persona attached", async () => {
    const user = userEvent.setup();
    renderList(<PersonaListView />);

    const useBtn = screen.getByRole("button", {
      name: "Use persona V08 Valencia in environment",
    });
    await user.click(useBtn);

    await waitFor(() =>
      expect(listHarnessEnvironments).toHaveBeenCalledWith({
        agentType: "chat",
        status: "completed",
        search: undefined,
        limit: 50,
      }),
    );

    const bankingRow = await screen.findByTestId("use-persona-env-env-banking");
    await user.click(bankingRow);

    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-banking?run=1&persona=persona-valencia-1",
      { state: { personaName: "V08 Valencia" } },
    );
  });

  it("shows saved languages and Use in environment button in the Persona Info drawer", async () => {
    const user = userEvent.setup();
    renderList(<PersonaListView />);

    await user.click(screen.getByText("V08 Valencia"));
    expect(await screen.findByText("Spanish")).toBeInTheDocument();
    const drawerUseBtn = await screen.findByRole("button", {
      name: "Use in environment",
    });
    await user.click(drawerUseBtn);
    expect(
      await screen.findByTestId("use-persona-env-env-banking"),
    ).toBeInTheDocument();
  });

  it("keeps the Personas tab subtitle aligned with the shipped Use in environment action", () => {
    expect(ENVIRONMENTS_HEADER.personasSubtitle).toContain(
      "Use in environment",
    );
  });
});
