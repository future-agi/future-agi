import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { FormProvider, useForm } from "react-hook-form";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import CreateScenariosForm from "../CreateScenariosForm";
import { getReplaySessionsFormDefaultValues } from "../common";

const mockPost = vi.fn();
const mockEnqueueSnackbar = vi.fn();
let mockCreatedReplay = null;

vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => mockPost(...args) },
  endpoints: {
    agentDefinitions: {
      create: "/simulate/agent-definitions/create/",
      createVersion: (id) =>
        `/simulate/agent-definitions/${id}/versions/create/`,
    },
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("../useReplayConfiguration", () => ({
  useReplayConfiguration: () => ({
    textContent: { agentDefinitionDescription: "" },
  }),
}));

vi.mock("../store", () => ({
  useReplaySessionsStoreShallow: (selector) =>
    selector({ createdReplay: mockCreatedReplay }),
  useSessionsGridStoreShallow: (selector) =>
    selector({ selectAll: false, toggledNodes: [], totalRowCount: 0 }),
}));

vi.mock("../../../../scenarios/PersonaSection", () => ({
  default: () => null,
}));

// Render the dialog's extra actions inline; the dialog itself is not under test.
vi.mock("src/components/ExpandableTextField/ExpandableTextFiels", () => ({
  default: ({ children, otherActions }) => (
    <div>
      {children}
      {otherActions}
    </div>
  ),
}));

const Harness = ({ replay }) => {
  const methods = useForm({
    defaultValues: getReplaySessionsFormDefaultValues(replay),
  });
  return (
    <FormProvider {...methods}>
      <CreateScenariosForm />
    </FormProvider>
  );
};

Harness.propTypes = { replay: PropTypes.object };

const renderForm = (replay) => {
  mockCreatedReplay = replay;
  return render(<Harness replay={replay} />);
};

const saveButton = () =>
  screen.getByRole("button", { name: "Save Agent Definition" });

describe("CreateScenariosForm - Save Agent Definition", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockEnqueueSnackbar.mockReset();
  });

  it("creates a text agent with the snake_case body, then saves a version of it", async () => {
    mockPost.mockResolvedValueOnce({ data: { agent: { id: "agent-new" } } });
    renderForm({
      id: "replay-1",
      exists: false,
      suggestions: {
        agent_type: "text",
        agent_name: "Support bot",
        agent_description: "You help customers.",
        agent_editable: true,
      },
    });

    fireEvent.click(saveButton());

    await waitFor(() => expect(mockPost).toHaveBeenCalledTimes(1));
    expect(mockPost).toHaveBeenCalledWith(
      "/simulate/agent-definitions/create/",
      {
        agent_name: "Support bot",
        agent_type: "text",
        description: "You help customers.",
        commit_message: "Agent definition created from sessions",
        inbound: true,
        languages: ["en"],
        replay_session_id: "replay-1",
      },
    );
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Agent definition created successfully",
        { variant: "success" },
      ),
    );

    mockPost.mockResolvedValueOnce({ data: {} });
    fireEvent.click(saveButton());

    await waitFor(() => expect(mockPost).toHaveBeenCalledTimes(2));
    expect(mockPost).toHaveBeenLastCalledWith(
      "/simulate/agent-definitions/agent-new/versions/create/",
      {
        agent_name: "Support bot",
        description: "You help customers.",
        commit_message: "Agent definition updated from sessions",
      },
    );
  });

  it("saves only the edited fields as a version of an existing agent", async () => {
    mockPost.mockResolvedValueOnce({ data: {} });
    renderForm({
      id: "replay-2",
      exists: true,
      agent_definition_id: "agent-1",
      suggestions: {
        agent_type: "voice",
        agent_name: "Caller",
        agent_description: "Answer calls.",
        agent_editable: true,
      },
    });

    fireEvent.click(saveButton());

    await waitFor(() => expect(mockPost).toHaveBeenCalledTimes(1));
    expect(mockPost).toHaveBeenCalledWith(
      "/simulate/agent-definitions/agent-1/versions/create/",
      {
        agent_name: "Caller",
        description: "Answer calls.",
        commit_message: "Agent definition updated from sessions",
      },
    );
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Agent definition updated successfully",
        { variant: "success" },
      ),
    );
  });

  it("disables saving a voice replay that has no agent yet", () => {
    renderForm({
      id: "replay-4",
      exists: false,
      suggestions: {
        agent_type: "voice",
        agent_name: "Caller",
        agent_description: "Answer calls.",
        agent_editable: true,
      },
    });

    expect(saveButton()).toBeDisabled();
    fireEvent.click(saveButton());
    expect(mockPost).not.toHaveBeenCalled();
  });
});
