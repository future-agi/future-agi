import React, { useEffect, useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router";
import Evals from "../Evals";
import {
  useEvalDrawerDirty,
  useEvalDrawerSuppressEscape,
} from "../evalDrawerContext";

vi.mock("src/sections/evals/components/EvalsListView", () => ({
  default: function MockEvalsListView() {
    const navigate = useNavigate();
    const [filter, setFilter] = useState("");
    return (
      <div data-testid="evals-list-view">
        <input
          aria-label="Search evaluations"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        />
        <button
          type="button"
          onClick={() => navigate("/dashboard/evaluations/create")}
        >
          Create evals
        </button>
        <button
          type="button"
          onClick={() => navigate("/dashboard/evaluations/toxicity")}
        >
          toxicity
        </button>
      </div>
    );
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

function DirtyCreateBody() {
  const [draftName, setDraftName] = useState("");
  useEvalDrawerDirty(Boolean(draftName.trim()));
  return (
    <div data-testid="eval-create-body">
      <input
        aria-label="Draft eval name"
        value={draftName}
        onChange={(e) => setDraftName(e.target.value)}
      />
    </div>
  );
}

function NestedPanelEvalBody() {
  const [panelOpen, setPanelOpen] = useState(false);
  useEvalDrawerSuppressEscape(panelOpen);

  useEffect(() => {
    if (!panelOpen) return undefined;
    const handler = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setPanelOpen(false);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [panelOpen]);

  return (
    <div data-testid="eval-detail-body">
      Eval detail
      <button type="button" onClick={() => setPanelOpen(true)}>
        Open log
      </button>
      {panelOpen && <div data-testid="nested-log-panel">Log detail</div>}
    </div>
  );
}

function renderEvaluationsRoutes(initialEntry) {
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <LocationProbe />
        <Routes>
          <Route path="/dashboard/evaluations" element={<Evals />}>
            <Route index element={null} />
            <Route path="create" element={<DirtyCreateBody />} />
            <Route
              path="create/:draftId"
              element={
                <div data-testid="eval-create-draft-body">Create draft</div>
              }
            />
            <Route path=":evalId" element={<NestedPanelEvalBody />} />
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

  it("opens create and detail in the side drawer from the list and preserves list filter state on close", () => {
    renderEvaluationsRoutes("/dashboard/evaluations");

    const searchInput = screen.getByLabelText("Search evaluations");
    fireEvent.change(searchInput, { target: { value: "tox" } });
    expect(searchInput).toHaveValue("tox");

    fireEvent.click(screen.getByRole("button", { name: "toxicity" }));
    expect(screen.getByTestId("current-path")).toHaveTextContent(
      "/dashboard/evaluations/toxicity",
    );
    expect(screen.getByTestId("evaluation-detail-drawer")).toBeInTheDocument();
    expect(screen.getByTestId("eval-detail-body")).toBeInTheDocument();
    expect(screen.getByTestId("evals-list-view")).toBeInTheDocument();

    fireEvent.keyDown(screen.getByTestId("evaluation-detail-drawer"), {
      key: "Escape",
      code: "Escape",
    });
    expect(screen.getByTestId("current-path")).toHaveTextContent(
      "/dashboard/evaluations",
    );
    expect(screen.getByLabelText("Search evaluations")).toHaveValue("tox");
  });

  it.each([
    ["/dashboard/evaluations/create", "eval-create-body"],
    ["/dashboard/evaluations/create/draft-123", "eval-create-draft-body"],
    ["/dashboard/evaluations/eval-42", "eval-detail-body"],
  ])(
    "renders direct deep-link %s inside the right-side drawer over the evaluations list",
    (route, bodyTestId) => {
      renderEvaluationsRoutes(route);

      expect(screen.getByTestId("evals-list-view")).toBeInTheDocument();
      const drawerPaper = screen.getByTestId("evaluation-detail-drawer");
      expect(drawerPaper).toBeInTheDocument();
      expect(screen.getByTestId(bodyTestId)).toBeInTheDocument();
    },
  );

  it("navigates back to /dashboard/evaluations when closing a clean drawer via Escape", () => {
    renderEvaluationsRoutes("/dashboard/evaluations/eval-42");

    const drawerPaper = screen.getByTestId("evaluation-detail-drawer");
    fireEvent.keyDown(drawerPaper, { key: "Escape", code: "Escape" });

    expect(screen.getByTestId("current-path")).toHaveTextContent(
      "/dashboard/evaluations",
    );
    expect(screen.getByTestId("evals-list-view")).toBeInTheDocument();
  });

  it("prompts before discarding unsaved changes when Escape is pressed on a dirty drawer", () => {
    renderEvaluationsRoutes("/dashboard/evaluations");

    fireEvent.click(screen.getByRole("button", { name: "Create evals" }));
    const draftInput = screen.getByLabelText("Draft eval name");
    fireEvent.change(draftInput, { target: { value: "My new safety eval" } });

    fireEvent.keyDown(screen.getByTestId("evaluation-detail-drawer"), {
      key: "Escape",
      code: "Escape",
    });

    expect(screen.getByText("Discard unsaved changes?")).toBeInTheDocument();
    expect(screen.getByTestId("current-path")).toHaveTextContent(
      "/dashboard/evaluations/create",
    );

    // Keep editing preserves draft input and keeps the drawer open.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByLabelText("Draft eval name")).toHaveValue(
      "My new safety eval",
    );

    // Pressing Escape again and clicking Discard closes the drawer.
    fireEvent.keyDown(screen.getByTestId("evaluation-detail-drawer"), {
      key: "Escape",
      code: "Escape",
    });
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.getByTestId("current-path")).toHaveTextContent(
      "/dashboard/evaluations",
    );
  });

  it("lets an open inner panel handle Escape before closing the outer evaluation drawer", () => {
    renderEvaluationsRoutes("/dashboard/evaluations/eval-42");

    fireEvent.click(screen.getByRole("button", { name: "Open log" }));
    expect(screen.getByTestId("nested-log-panel")).toBeInTheDocument();

    // First Escape closes only the inner panel; outer drawer stays on the eval route.
    fireEvent.keyDown(screen.getByTestId("evaluation-detail-drawer"), {
      key: "Escape",
      code: "Escape",
    });
    expect(screen.queryByTestId("nested-log-panel")).not.toBeInTheDocument();
    expect(screen.getByTestId("current-path")).toHaveTextContent(
      "/dashboard/evaluations/eval-42",
    );

    // Second Escape closes the outer drawer back to the evaluations list.
    fireEvent.keyDown(screen.getByTestId("evaluation-detail-drawer"), {
      key: "Escape",
      code: "Escape",
    });
    expect(screen.getByTestId("current-path")).toHaveTextContent(
      "/dashboard/evaluations",
    );
  });
});
