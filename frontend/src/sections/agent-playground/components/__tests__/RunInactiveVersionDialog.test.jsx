import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import RunInactiveVersionDialog from "../RunInactiveVersionDialog";
import { useAgentPlaygroundStore, useWorkflowRunStore } from "../../store";

const h = vi.hoisted(() => ({ runWorkflow: vi.fn() }));
vi.mock("../../hooks/useWorkflowExecution", () => ({
  default: () => ({ runWorkflow: h.runWorkflow }),
}));

describe("RunInactiveVersionDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useWorkflowRunStore.getState().reset();
    useAgentPlaygroundStore.setState({
      currentAgent: { version_name: "Version 2", version_status: "inactive" },
    });
  });
  const open = () => {
    render(<RunInactiveVersionDialog />);
    expect(screen.queryByRole("dialog")).toBeNull();
    act(() => useWorkflowRunStore.getState().setRunInactiveDialogOpen(true));
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "Version 2 is inactive. Runs always use the active version",
    );
  };

  it("leaves the active version alone on Cancel", async () => {
    open();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(h.runWorkflow).not.toHaveBeenCalled();
  });

  it("activates and runs only when told to", () => {
    open();
    fireEvent.click(
      screen.getByRole("button", { name: "Make active and run" }),
    );
    expect(h.runWorkflow).toHaveBeenCalledWith({ activateInactive: true });
  });
});
