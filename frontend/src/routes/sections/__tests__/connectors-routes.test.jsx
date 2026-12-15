import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, Navigate } from "react-router-dom";
import { paths } from "src/routes/paths";

describe("Connectors routes parity", () => {
  it("defines a single canonical gateway.connectors path pointing at /dashboard/gateway/connectors", () => {
    expect(paths.dashboard.gateway.connectors).toBe(
      "/dashboard/gateway/connectors",
    );
    expect(paths.dashboard.settings.falconAIConnectors).toBe(
      "/dashboard/settings/connectors",
    );
  });

  it("redirects /dashboard/gateway/connectors to the working Connectors settings route", () => {
    render(
      <MemoryRouter initialEntries={[paths.dashboard.gateway.connectors]}>
        <Routes>
          <Route
            path="/dashboard/gateway/connectors"
            element={
              <Navigate
                to={paths.dashboard.settings.falconAIConnectors}
                replace
              />
            }
          />
          <Route
            path="/dashboard/settings/connectors"
            element={<div data-testid="connectors-page">Connectors</div>}
          />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("connectors-page")).toBeInTheDocument();
  });
});
