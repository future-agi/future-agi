import React from "react";
import { FormProvider, useForm } from "react-hook-form";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CreateScenariosForm from "../CreateScenariosForm";
import { useReplaySessionsStore, useSessionsGridStore } from "../store";

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  getAgentDefinitionCreationErrorMessage: () => "",
  useCreateAgentDefinition: () => ({ mutate: vi.fn(), isPending: false }),
  useCreateAgentDefinitionVersion: () => ({
    mutate: vi.fn(),
    isPending: false,
  }),
}));
vi.mock("../useReplayConfiguration", () => ({
  useReplayConfiguration: () => ({
    textContent: { agentDefinitionDescription: "" },
  }),
}));
vi.mock("../../../../scenarios/PersonaSection", () => ({
  default: () => null,
}));

const Wrapped = () => {
  const methods = useForm({
    defaultValues: { scenarioName: "s", numOfScenarios: 1 },
  });
  return (
    <FormProvider {...methods}>
      <CreateScenariosForm />
    </FormProvider>
  );
};

describe("Replay drawer session count", () => {
  afterEach(() => {
    useReplaySessionsStore.setState({ createdReplay: null });
    useSessionsGridStore.setState({
      selectAll: false,
      toggledNodes: [],
      totalRowCount: 0,
    });
  });

  it("shows the count the API resolved, not one derived from the grid", () => {
    useSessionsGridStore.setState({
      selectAll: true,
      totalRowCount: 10,
      toggledNodes: ["x"],
    });
    useReplaySessionsStore.setState({
      createdReplay: {
        selected_count: 3,
        ids: ["a", "b", "c"],
        suggestions: { agent_type: "text" },
      },
    });
    render(<Wrapped />);
    const label = screen.getByText(/# sessions:/);
    expect(label).toHaveTextContent("# sessions: 3");
    expect(label).not.toHaveTextContent("9");
  });
});
