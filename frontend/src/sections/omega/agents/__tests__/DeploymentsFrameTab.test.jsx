import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it } from "vitest";

import DeploymentsFrame from "src/sections/omega/deployments/components/DeploymentsFrame";

function Probe() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname}</div>;
}

function renderAt(path) {
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[path]}>
        <DeploymentsFrame title="Deployments">
          <p>content</p>
        </DeploymentsFrame>
        <Probe />
      </MemoryRouter>
    </HelmetProvider>,
  );
}

const SECTIONS = "Deployments sections";

describe("DeploymentsFrame section tabs", () => {
  it("offers Deployments and Agents tabs at /dashboard/deployments", () => {
    renderAt("/dashboard/deployments");
    expect(screen.getByRole("tablist", { name: SECTIONS })).toBeInTheDocument();
    const agents = screen.getByRole("tab", { name: "Agents" });
    expect(agents.closest("a")).toHaveAttribute(
      "href",
      "/dashboard/deployments/agents",
    );
    expect(screen.getByRole("tab", { name: "Deployments" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(agents).toHaveAttribute("aria-selected", "false");
  });

  it("selects Agents at /dashboard/deployments/agents", () => {
    renderAt("/dashboard/deployments/agents");
    expect(screen.getByRole("tab", { name: "Agents" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("tab", { name: "Deployments" })).toHaveAttribute(
      "aria-selected",
      "false",
    );
  });

  it("offers the tabs at /dashboard/deployments/ with a trailing slash", () => {
    renderAt("/dashboard/deployments/");
    expect(screen.getByRole("tab", { name: "Deployments" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("keeps Agents selected on an agent record", () => {
    renderAt("/dashboard/deployments/agents/hosted/agt_x");
    expect(screen.getByRole("tab", { name: "Agents" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it.each([
    "/dashboard/deployments/dep-0123456789abcdef",
    "/dashboard/deployments/new",
    "/dashboard/deployments/secrets",
    "/dashboard/deployments/agentsx",
  ])("shows no tabs at %s", (path) => {
    renderAt(path);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Deployments",
    );
    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  });

  it("clicking the Agents tab navigates to the agents list", () => {
    renderAt("/dashboard/deployments");
    fireEvent.click(screen.getByRole("tab", { name: "Agents" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/deployments/agents",
    );
  });

  it("renders its title and no tabs without any router", () => {
    render(
      <HelmetProvider>
        <DeploymentsFrame title="Deployments">
          <p>content</p>
        </DeploymentsFrame>
      </HelmetProvider>,
    );
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Deployments",
    );
    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  });
});
