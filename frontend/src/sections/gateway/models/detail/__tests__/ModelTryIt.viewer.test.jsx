import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import ModelTryIt from "../ModelTryIt";

const state = vi.hoisted(() => ({ level: 1, stream: vi.fn() }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));
vi.mock("../../../components/gateway-test-request", async (original) => ({
  ...(await original()),
  streamGatewayTest: (...args) => state.stream(...args),
}));

const REASON = /Viewers have read-only access and cannot run a model here/;

function openWithPrompt() {
  render(
    <ModelTryIt
      row={{ id: "openai/gpt-4o-mini", name: "GPT-4o Mini", model: {} }}
      gatewayId="gw-1"
      baseUrl="http://localhost:8090/v1"
      delegatedPlaygroundAvailable
    />,
  );
  const input = screen.getByTestId("try-prompt-input");
  fireEvent.change(input, { target: { value: "hello" } });
  return input;
}

// The server refuses a test call below the organization Member level
// (agentcc/permissions.py IsOrganizationMemberOrAbove).
describe("Try it by role", () => {
  beforeEach(() => {
    state.stream.mockReset();
    state.stream.mockReturnValue(new Promise(() => {}));
  });

  it("does not let a Viewer send a prompt, and says why", () => {
    state.level = 1;
    const input = openWithPrompt();
    expect(screen.getByTestId("try-run-btn")).toBeDisabled();
    expect(screen.getByTestId("starter-pill-reasoning")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    expect(state.stream).not.toHaveBeenCalled();
    expect(screen.getByText(REASON)).toBeInTheDocument();
  });

  it.each([3, 8, null])("lets org level %s send one", (level) => {
    state.level = level;
    const input = openWithPrompt();
    expect(screen.getByTestId("try-run-btn")).toBeEnabled();
    expect(screen.queryByText(REASON)).toBeNull();
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    expect(state.stream).toHaveBeenCalledTimes(1);
  });
});
