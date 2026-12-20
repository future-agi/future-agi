import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";

import CustomizePanel from "../CustomizePanel";

const mocks = vi.hoisted(() => ({
  listSkills: vi.fn(),
  getSkill: vi.fn(),
  createSkill: vi.fn(),
  updateSkill: vi.fn(),
  deleteSkill: vi.fn(),
  fetchConnectors: vi.fn(),
  getConnector: vi.fn(),
  deleteConnector: vi.fn(),
  updateConnectorTools: vi.fn(),
  discoverConnectorTools: vi.fn(),
  authenticateConnector: vi.fn(),
  falconAIQueryKeys: {
    connector: (id) => ["falcon-ai", "connector", id],
  },
}));

vi.mock("../../hooks/useFalconAPI", () => mocks);

const BUILTIN_SKILL = {
  id: "builtin-build-dataset",
  name: "Build a Dataset",
  slug: "build-dataset",
  description: "Create datasets from existing records or generate synthetic data.",
  icon: "mdi:database-plus",
  is_builtin: true,
  is_active: true,
  instructions: "Help the user create a dataset.",
  trigger_phrases: ["build dataset", "create dataset"],
  tool_names: [
    "create_dataset",
    "create_dataset_column",
    "add_dataset_rows",
    "get_dataset",
    "list_datasets",
    "list_error_cluster_traces",
    "get_trace",
  ],
  example_trajectories: [
    {
      user: "Build me a customer support QA dataset",
      steps: [
        { tool: "create_dataset", params: { new_dataset_name: "support-qa" } },
      ],
    },
  ],
};

const renderCustomize = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <CustomizePanel />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.fetchConnectors.mockResolvedValue({ results: [] });
  mocks.createSkill.mockResolvedValue({
    status: true,
    result: { ...BUILTIN_SKILL, id: "custom-copy-1", is_builtin: false },
  });
  mocks.updateSkill.mockResolvedValue({ status: true, result: {} });
});

describe("CustomizePanel skill duplicate", () => {
  it("preserves tool_names and example_trajectories when duplicating a built-in skill", async () => {
    const {
      instructions: _omitInstructions,
      example_trajectories: _omitTrajectories,
      ...listRow
    } = BUILTIN_SKILL;
    mocks.listSkills.mockResolvedValue({ results: [listRow] });
    mocks.getSkill.mockResolvedValue({ result: BUILTIN_SKILL });

    renderCustomize();

    fireEvent.click(await screen.findByText(BUILTIN_SKILL.name));
    await screen.findByText(BUILTIN_SKILL.instructions);

    fireEvent.click(screen.getByText("Duplicate"));
    fireEvent.click(screen.getByRole("button", { name: /save/i }));

    await waitFor(() => {
      expect(mocks.createSkill).toHaveBeenCalledTimes(1);
    });

    expect(mocks.createSkill).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "Build a Dataset (copy)",
        description: BUILTIN_SKILL.description,
        icon: BUILTIN_SKILL.icon,
        instructions: BUILTIN_SKILL.instructions,
        trigger_phrases: BUILTIN_SKILL.trigger_phrases,
        tool_names: BUILTIN_SKILL.tool_names,
        example_trajectories: BUILTIN_SKILL.example_trajectories,
      }),
    );
  });

  it("omits example_trajectories when updating an existing custom skill", async () => {
    const customSkill = {
      ...BUILTIN_SKILL,
      id: "custom-skill-1",
      name: "Custom Dataset Builder",
      is_builtin: false,
    };
    mocks.listSkills.mockResolvedValue({ results: [customSkill] });
    mocks.getSkill.mockResolvedValue({ result: customSkill });

    renderCustomize();

    fireEvent.click(await screen.findByText(customSkill.name));
    await screen.findByText(customSkill.instructions);

    fireEvent.click(screen.getByText("Edit skill"));
    fireEvent.click(screen.getByRole("button", { name: /save/i }));

    await waitFor(() => {
      expect(mocks.updateSkill).toHaveBeenCalledTimes(1);
    });

    const [id, payload] = mocks.updateSkill.mock.calls[0];
    expect(id).toBe("custom-skill-1");
    expect(payload).not.toHaveProperty("example_trajectories");
    expect(payload.tool_names).toEqual(customSkill.tool_names);
  });
});
