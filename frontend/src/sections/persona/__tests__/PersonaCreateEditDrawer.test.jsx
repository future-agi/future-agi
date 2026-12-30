import React from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import { AGENT_TYPES } from "src/sections/agents/constants";
import PersonaCreateEditDrawer from "../PersonaCreateEdit/PersonaCreateEditDrawer";
import DuplicatePersonas from "../PersonaCreateEdit/DuplicatePersonas";
import PersonaDrawer from "../PersonaDrawer";

vi.mock("../PersonaListView", () => {
  const MockPersonaListView = ({ onCreatePersona }) => (
    <button type="button" onClick={onCreatePersona}>
      Open create form
    </button>
  );
  MockPersonaListView.propTypes = {
    onCreatePersona: PropTypes.func,
  };
  return { default: MockPersonaListView };
});

describe("Persona drawer and dialog close buttons", () => {
  it("labels the Close button in PersonaCreateEditDrawer type picker and calls onClose", async () => {
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(
      <PersonaCreateEditDrawer
        open
        onClose={onClose}
        updatePersonaType={vi.fn()}
      />,
    );

    const closeButton = screen.getByRole("button", { name: "Close" });
    expect(closeButton).toBeInTheDocument();
    await user.click(closeButton);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("labels the Close button in PersonaCreateEditDrawer create form and calls onClose", async () => {
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(
      <PersonaCreateEditDrawer
        open
        onClose={onClose}
        personaCreateEditType={AGENT_TYPES.CHAT}
        updatePersonaType={vi.fn()}
      />,
    );

    expect(screen.getByText("Create persona")).toBeInTheDocument();
    const closeButton = screen.getByRole("button", { name: "Close" });
    expect(closeButton).toBeInTheDocument();
    await user.click(closeButton);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("labels the Close buttons in PersonaDrawer list and create views", async () => {
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(
      <PersonaDrawer
        open
        onClose={onClose}
        onAddPersonas={vi.fn()}
        personaCreateEditType={AGENT_TYPES.CHAT}
      />,
    );

    const listCloseButton = screen.getByRole("button", { name: "Close" });
    expect(listCloseButton).toBeInTheDocument();
    await user.click(listCloseButton);
    expect(onClose).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Open create form" }));
    const createContainer =
      screen.getByText("Create persona").closest("form").parentElement;
    const createCloseButton = within(createContainer).getByRole("button", {
      name: "Close",
    });
    expect(createCloseButton).toBeInTheDocument();
    await user.click(createCloseButton);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("labels the Close button in DuplicatePersonas dialog and calls onClose", async () => {
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(
      <DuplicatePersonas open onClose={onClose} personaId="persona-1" />,
    );

    const closeButton = screen.getByRole("button", { name: "Close" });
    expect(closeButton).toBeInTheDocument();
    await user.click(closeButton);
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
