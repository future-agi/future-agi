import React from "react";
import { FormProvider, useForm } from "react-hook-form";
import PropTypes from "prop-types";
import { afterEach, describe, expect, it, vi } from "vitest";

import { render, screen } from "src/utils/test-utils";

import CreateScenariosForm from "../CreateScenariosForm";
import { getReplaySessionsFormDefaultValues } from "../common";
import ReplayConfigurationContext from "../useReplayConfiguration";
import { resetReplaySessionsStore, useReplaySessionsStore } from "../store";

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  getAgentDefinitionCreationErrorMessage: () => "",
  useCreateAgentDefinition: () => ({ mutate: vi.fn(), isPending: false }),
  useCreateAgentDefinitionVersion: () => ({
    mutate: vi.fn(),
    isPending: false,
  }),
}));

vi.mock("src/sections/scenarios/PersonaSection", () => ({
  default: () => null,
}));

const createdReplay = (agentEditable) => ({
  id: "replay-1",
  agent_definition_id: "agent-1",
  exists: true,
  suggestions: {
    agent_name: "Linked agent",
    agent_description: "Linked agent prompt",
    agent_type: "text",
    scenario_name: "scenario",
    version_name: "v1",
    agent_editable: agentEditable,
  },
});

const Harness = ({ replay }) => {
  const methods = useForm({
    defaultValues: getReplaySessionsFormDefaultValues(replay),
  });
  return (
    <ReplayConfigurationContext.Provider
      value={{ textContent: { agentDefinitionDescription: "Description" } }}
    >
      <FormProvider {...methods}>
        <CreateScenariosForm />
      </FormProvider>
    </ReplayConfigurationContext.Provider>
  );
};

Harness.propTypes = { replay: PropTypes.object.isRequired };

const renderForm = (agentEditable) => {
  const replay = createdReplay(agentEditable);
  useReplaySessionsStore.setState({ createdReplay: replay });
  render(<Harness replay={replay} />);
};

const nameField = () =>
  screen.getByRole("textbox", { name: /agent definition/i });
const promptField = () =>
  screen.getByRole("textbox", { name: /agent prompt/i });

describe("CreateScenariosForm agent fields", () => {
  afterEach(() => resetReplaySessionsStore());

  it("locks the agent fields when replay reuses the agent unchanged", () => {
    renderForm(false);

    expect(nameField()).toBeDisabled();
    expect(promptField()).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: "Save Agent Definition" }),
    ).not.toBeInTheDocument();
  });

  it("lets the user edit the agent when replay may update it", () => {
    renderForm(true);

    expect(nameField()).toBeEnabled();
    expect(promptField()).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Save Agent Definition" }),
    ).toBeInTheDocument();
  });
});
