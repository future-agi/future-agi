import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import BudgetsTabRedirect from "./BudgetsTabRedirect";
import { budgetsTabTarget } from "./budgetsTabTargets";

function Landed() {
  const location = useLocation();
  return (
    <div data-testid="landed">
      {location.pathname}
      {location.search}
    </div>
  );
}

function renderAt(url) {
  render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route
          path="/dashboard/gateway/budgets/:tab"
          element={<BudgetsTabRedirect />}
        />
        <Route path="*" element={<Landed />} />
      </Routes>
    </MemoryRouter>,
  );
  return screen.getByTestId("landed").textContent;
}

describe("BudgetsTabRedirect", () => {
  it("opens the API keys page for the old Access tab", () => {
    expect(renderAt("/dashboard/gateway/budgets/access")).toBe(
      "/dashboard/gateway/keys",
    );
  });

  it("opens the request logs for the old Audit tab, keeping the query", () => {
    expect(renderAt("/dashboard/gateway/budgets/audit?gateway=default")).toBe(
      "/dashboard/gateway/logs?gateway=default",
    );
  });

  it("gives Access and Audit distinct destinations", () => {
    expect(budgetsTabTarget("access")).not.toBe(budgetsTabTarget("audit"));
  });

  it.each(["dashboard", "config", "unknown", "constructor", "__proto__"])(
    "opens the budgets page for the %s tab",
    (tab) => {
      expect(renderAt(`/dashboard/gateway/budgets/${tab}`)).toBe(
        "/dashboard/gateway/budgets",
      );
    },
  );
});
