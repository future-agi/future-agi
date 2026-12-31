/* eslint-disable react/prop-types -- stand-ins take the real components' props */
import React, { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router";
import Evals from "../Evals";
import { useEvalDrawerDirty, useEvalRequestClose } from "../evalDrawerContext";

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

function EvalPageBody({ testId }) {
  const [draftName, setDraftName] = useState("");
  const requestClose = useEvalRequestClose();
  useEvalDrawerDirty(Boolean(draftName.trim()));
  return (
    <div data-testid={testId}>
      <button type="button" onClick={requestClose}>
        Evals List
      </button>
      <input
        aria-label="Draft eval name"
        value={draftName}
        onChange={(e) => setDraftName(e.target.value)}
      />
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
            <Route
              path="create"
              element={<EvalPageBody testId="eval-create-body" />}
            />
            <Route
              path="create/:draftId"
              element={<EvalPageBody testId="eval-create-draft-body" />}
            />
            <Route
              path=":evalId"
              element={<EvalPageBody testId="eval-detail-body" />}
            />
          </Route>
        </Routes>
      </MemoryRouter>
    </HelmetProvider>,
  );
}

const currentPath = () => screen.getByTestId("current-path").textContent;

const expectFullPage = (bodyTestId) => {
  expect(screen.getByTestId("evaluation-full-page")).toContainElement(
    screen.getByTestId(bodyTestId),
  );
  // No drawer, and no list mounted behind the page.
  expect(document.querySelector(".MuiDrawer-root")).toBeNull();
  expect(document.querySelector(".MuiBackdrop-root")).toBeNull();
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(screen.queryByTestId("evals-list-view")).not.toBeInTheDocument();
  expect(
    screen.queryByRole("heading", { name: "Evaluations" }),
  ).not.toBeInTheDocument();
};

const expectList = () => {
  expect(currentPath()).toBe("/dashboard/evaluations");
  expect(screen.getByTestId("evals-list-view")).toBeInTheDocument();
  expect(
    screen.getByRole("heading", { name: "Evaluations" }),
  ).toBeInTheDocument();
  expect(screen.queryByTestId("evaluation-full-page")).not.toBeInTheDocument();
};

describe("Evals create and detail open as a full page", () => {
  it.each(["/dashboard/evaluations", "/dashboard/evaluations/"])(
    "shows the list on %s",
    (route) => {
      renderEvaluationsRoutes(route);

      expect(screen.getByTestId("evals-list-view")).toBeInTheDocument();
      expect(
        screen.queryByTestId("evaluation-full-page"),
      ).not.toBeInTheDocument();
    },
  );

  it.each([
    ["/dashboard/evaluations/create", "eval-create-body"],
    ["/dashboard/evaluations/create/draft-123", "eval-create-draft-body"],
    ["/dashboard/evaluations/eval-42", "eval-detail-body"],
  ])("renders %s full page with no list behind it", (route, bodyTestId) => {
    renderEvaluationsRoutes(route);

    expectFullPage(bodyTestId);
  });

  it.each([
    ["Create evals", "/dashboard/evaluations/create", "eval-create-body"],
    ["toxicity", "/dashboard/evaluations/toxicity", "eval-detail-body"],
  ])(
    "opens %s from the list full page and goes back to the list",
    (button, path, bodyTestId) => {
      renderEvaluationsRoutes("/dashboard/evaluations");

      fireEvent.click(screen.getByRole("button", { name: button }));
      expect(currentPath()).toBe(path);
      expectFullPage(bodyTestId);

      fireEvent.click(screen.getByRole("button", { name: "Evals List" }));
      expectList();
      expect(
        screen.queryByText("Discard unsaved changes?"),
      ).not.toBeInTheDocument();
    },
  );

  it("does not leave the page on Escape", () => {
    renderEvaluationsRoutes("/dashboard/evaluations/eval-42");

    fireEvent.keyDown(screen.getByTestId("eval-detail-body"), {
      key: "Escape",
      code: "Escape",
    });

    expect(currentPath()).toBe("/dashboard/evaluations/eval-42");
    expectFullPage("eval-detail-body");
  });

  it.each([
    ["/dashboard/evaluations/create", "eval-create-body"],
    ["/dashboard/evaluations/eval-42", "eval-detail-body"],
  ])(
    "asks before unsaved changes on %s are lost",
    async (route, bodyTestId) => {
      renderEvaluationsRoutes(route);

      fireEvent.change(screen.getByLabelText("Draft eval name"), {
        target: { value: "My new safety eval" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Evals List" }));

      expect(screen.getByText("Discard unsaved changes?")).toBeInTheDocument();
      expect(
        screen.getByText(
          "You have unsaved changes to this evaluation. Discard them and leave this page?",
        ),
      ).toBeInTheDocument();
      expect(currentPath()).toBe(route);

      // Cancel stays on the page with the edit in place.
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      await waitFor(() =>
        expect(
          screen.queryByText("Discard unsaved changes?"),
        ).not.toBeInTheDocument(),
      );
      expectFullPage(bodyTestId);
      expect(screen.getByLabelText("Draft eval name")).toHaveValue(
        "My new safety eval",
      );

      fireEvent.click(screen.getByRole("button", { name: "Evals List" }));
      fireEvent.click(screen.getByRole("button", { name: "Discard" }));
      expectList();
      expect(
        screen.queryByText("Discard unsaved changes?"),
      ).not.toBeInTheDocument();
    },
  );
});
