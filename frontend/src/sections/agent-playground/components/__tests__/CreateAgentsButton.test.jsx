import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import CreateAgentsButton from "../CreateAgentsButton";
import { BUILD_ENVIRONMENT_PATH, CONNECT_AGENT_PATH } from "../../agentsTabs";

const mockNavigate = vi.fn();
const mockCreateGraph = vi.fn();
const mockAvailability = { current: {} };

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useCreateGraph: () => ({ mutate: mockCreateGraph, isPending: false }),
}));

vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: () => mockAvailability.current,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

const renderButton = (props = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <CreateAgentsButton {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const openMenu = () =>
  fireEvent.click(screen.getByRole("button", { name: /new agent/i }));

describe("CreateAgentsButton", () => {
  beforeEach(() => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: true,
      canEdit: true,
      canRun: true,
    });
    mockNavigate.mockReset();
    mockCreateGraph.mockReset();
    mockAvailability.current = { data: { readingEnabled: true } };
  });

  it("offers Playground and Connect agents with their descriptions", () => {
    renderButton();
    openMenu();
    expect(screen.getByText("Playground")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Build and run multi-step AI agent workflows on a drag-and-drop canvas",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Connect agents")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Connect an agent that already runs, to test it in simulations",
      ),
    ).toBeInTheDocument();
  });

  it("sends Connect agents to the New agent page", () => {
    renderButton();
    openMenu();
    fireEvent.click(screen.getByText("Connect agents"));
    expect(CONNECT_AGENT_PATH).toBe("/dashboard/agents/connect");
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard/agents/connect");
    expect(mockCreateGraph).not.toHaveBeenCalled();
  });

  it("sends Connect agents to Environments while reading agents is off", () => {
    mockAvailability.current = { data: { readingEnabled: false } };
    renderButton();
    openMenu();
    fireEvent.click(screen.getByText("Connect agents"));
    expect(BUILD_ENVIRONMENT_PATH).toBe(
      "/dashboard/simulate/environments?tab=build",
    );
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments?tab=build",
    );
  });

  it("sends Connect agents to Environments until availability loads", () => {
    mockAvailability.current = { isLoading: true };
    renderButton();
    openMenu();
    fireEvent.click(screen.getByText("Connect agents"));
    expect(mockNavigate).toHaveBeenCalledWith(BUILD_ENVIRONMENT_PATH);
  });

  it("creates a playground agent from Playground", () => {
    renderButton();
    openMenu();
    fireEvent.click(screen.getByText("Playground"));
    expect(mockCreateGraph).toHaveBeenCalledTimes(1);
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("disables only Playground when the user can't create playground agents", () => {
    renderButton({ canCreatePlayground: false });
    openMenu();
    expect(screen.getByText("Playground").closest("li")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(
      screen.getByText("Connect agents").closest("li"),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("disables only Connect agents when the user can't connect agents", async () => {
    renderButton({ canCreatePlayground: true, canConnect: false });
    openMenu();
    expect(screen.getByText("Playground").closest("li")).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
    const connectItem = screen.getByText("Connect agents").closest("li");
    expect(connectItem).toHaveAttribute("aria-disabled", "true");
    fireEvent.mouseOver(connectItem.parentElement);
    expect(
      await screen.findByText("You don't have permission to connect agents."),
    ).toBeInTheDocument();
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("locks the top-level New agent button with ViewerLock when neither option is permitted", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    renderButton({ canCreatePlayground: false, canConnect: false });
    const button = screen.getByRole("button", { name: /new agent/i });
    expect(button).toBeDisabled();
    fireEvent.mouseOver(button.parentElement);
    expect(
      await screen.findByText(
        "You don't have permission to create or connect agents.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(button);
    expect(screen.queryByText("Connect agents")).toBeNull();
  });
});
