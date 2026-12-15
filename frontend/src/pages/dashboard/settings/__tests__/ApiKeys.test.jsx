import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { paths } from "src/routes/paths";
import ApiKeys from "../ApiKeys";

function Where() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname}</p>;
}

describe("ApiKeys settings page", () => {
  it("opens the Keys page instead of the old keys list", () => {
    render(
      <MemoryRouter initialEntries={[paths.dashboard.settings.apiKeys]}>
        <Routes>
          <Route
            path={paths.dashboard.settings.apiKeys}
            element={<ApiKeys />}
          />
          <Route path={paths.dashboard.keys} element={<Where />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("where")).toHaveTextContent("/dashboard/keys");
  });
});
