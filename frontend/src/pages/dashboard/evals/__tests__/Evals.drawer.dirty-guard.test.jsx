import React, { useState } from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";

vi.mock("src/sections/evals/components/EvalsListView", () => ({
  default: () => <div data-testid="evals-list-view">Evals List</div>,
}));

vi.mock("src/components/page-header", () => ({
  default: ({ title }) => <h1>{title}</h1>,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="icon" />,
}));

import Evals from "../Evals";
import { useEvalDrawerDirty } from "../evalDrawerContext";

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="current-path">{location.pathname}</div>;
}

function MockEvalForm({ label, initiallyDirty = false }) {
  const [dirty, setDirty] = useState(initiallyDirty);
  useEvalDrawerDirty(dirty);
  return (
    <div data-testid="mock-eval-drawer-content">
      <span>{label}</span>
      <button type="button" onClick={() => setDirty(true)}>
        Mark Dirty
      </button>
    </div>
  );
}

MockEvalForm.propTypes = {
  label: PropTypes.string.isRequired,
  initiallyDirty: PropTypes.bool,
};

function renderEvalsDrawer(initialPath, initiallyDirty = false) {
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[initialPath]}>
        <LocationProbe />
        <Routes>
          <Route path="/dashboard/evaluations" element={<Evals />}>
            <Route index element={null} />
            <Route
              path="create"
              element={
                <MockEvalForm
                  label="Create Eval Form"
                  initiallyDirty={initiallyDirty}
                />
              }
            />
            <Route
              path=":evalId"
              element={
                <MockEvalForm
                  label="Detail Eval Form"
                  initiallyDirty={initiallyDirty}
                />
              }
            />
          </Route>
        </Routes>
      </MemoryRouter>
    </HelmetProvider>,
  );
}

describe("Evals right-side drawer dirty-state guard on Esc & backdrop close", () => {
  it("closes immediately on Escape when the create form is clean", async () => {
    renderEvalsDrawer("/dashboard/evaluations/create", false);

    expect(screen.getByText("Create Eval Form")).toBeTruthy();

    fireEvent.keyDown(screen.getByRole("presentation"), {
      key: "Escape",
      code: "Escape",
    });

    await waitFor(() => {
      expect(screen.getByTestId("current-path").textContent).toBe(
        "/dashboard/evaluations",
      );
    });
    expect(screen.queryByText("Discard unsaved changes?")).toBeNull();
  });

  it("opens ConfirmDialog on Escape and backdrop click when dirty, keeping drawer open until confirmed", async () => {
    renderEvalsDrawer("/dashboard/evaluations/eval-123", true);

    expect(screen.getByText("Detail Eval Form")).toBeTruthy();

    // Backdrop click triggers the dirty confirm dialog instead of closing immediately
    const backdrop = document.querySelector(".MuiBackdrop-root");
    expect(backdrop).toBeTruthy();
    fireEvent.click(backdrop);

    expect(await screen.findByText("Discard unsaved changes?")).toBeTruthy();
    expect(screen.getByTestId("current-path").textContent).toBe(
      "/dashboard/evaluations/eval-123",
    );

    // Dismissing the confirm dialog keeps the user on the drawer
    fireEvent.click(screen.getByRole("button", { name: "Close dialog" }));
    await waitFor(() => {
      expect(screen.queryByText("Discard unsaved changes?")).toBeNull();
    });
    expect(screen.getByTestId("current-path").textContent).toBe(
      "/dashboard/evaluations/eval-123",
    );

    // Escape triggers the confirm dialog again; confirming discards and navigates back
    fireEvent.keyDown(screen.getByRole("presentation"), {
      key: "Escape",
      code: "Escape",
    });
    expect(await screen.findByText("Discard unsaved changes?")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    await waitFor(() => {
      expect(screen.getByTestId("current-path").textContent).toBe(
        "/dashboard/evaluations",
      );
    });
  });
});
