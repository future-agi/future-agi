import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import Evals from "../Evals";

vi.mock("src/sections/evals/components/EvalsListView", () => ({
  default: function MockEvalsListView() {
    return <div data-testid="evals-list-view">Evaluations list</div>;
  },
}));

vi.mock("src/components/page-header", () => ({
  default: function MockPageHeader({ title }) {
    return <h1>{title}</h1>;
  },
}));

function LocationProbe() {
  const location = useLocation();
  return <span data-testid="current-path">{location.pathname}</span>;
}

function renderEvaluationsRoutes(initialEntry) {
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <LocationProbe />
        <Routes>
          <Route path="/dashboard/evaluations" element={<Evals />}>
            <Route index element={null} />
            <Route
              path="create"
              element={<div data-testid="eval-create-body">Create eval</div>}
            />
            <Route
              path="create/:draftId"
              element={
                <div data-testid="eval-create-draft-body">Create draft</div>
              }
            />
            <Route
              path=":evalId"
              element={<div data-testid="eval-detail-body">Eval detail</div>}
            />
          </Route>
        </Routes>
      </MemoryRouter>
    </HelmetProvider>,
  );
}

describe("Evals right-side drawer layout", () => {
  it("keeps the drawer closed on /dashboard/evaluations", () => {
    renderEvaluationsRoutes("/dashboard/evaluations");

    expect(screen.getByTestId("evals-list-view")).toBeInTheDocument();
    expect(
      screen.queryByTestId("evaluation-detail-drawer"),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["/dashboard/evaluations/create", "eval-create-body"],
    ["/dashboard/evaluations/create/draft-123", "eval-create-draft-body"],
    ["/dashboard/evaluations/eval-42", "eval-detail-body"],
  ])(
    "renders %s inside the right-side drawer over the evaluations list",
    (route, bodyTestId) => {
      renderEvaluationsRoutes(route);

      expect(screen.getByTestId("evals-list-view")).toBeInTheDocument();
      const drawerPaper = screen.getByTestId("evaluation-detail-drawer");
      expect(drawerPaper).toBeInTheDocument();
      expect(screen.getByTestId(bodyTestId)).toBeInTheDocument();
    },
  );

  it("navigates back to /dashboard/evaluations when closing the drawer via Escape", () => {
    renderEvaluationsRoutes("/dashboard/evaluations/eval-42");

    const drawerPaper = screen.getByTestId("evaluation-detail-drawer");
    fireEvent.keyDown(drawerPaper, { key: "Escape", code: "Escape" });

    expect(screen.getByTestId("current-path")).toHaveTextContent(
      "/dashboard/evaluations",
    );
    expect(screen.getByTestId("evals-list-view")).toBeInTheDocument();
  });
});
