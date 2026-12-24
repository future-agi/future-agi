import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  rows: [],
  canRun: true,
  start: null,
}));

vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => state.canRun,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../whyList", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyInTopics: () => ({ on: true }),
  fetchExplanations: vi.fn(async () => state.rows),
}));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  startExplanation: (...args) => state.start(...args),
}));

import { enqueueSnackbar } from "notistack";
import EvalChangedLink from "../EvalChangedLink";
import { evalChangeRequest, savedEvalChange } from "../whyEntry";

const theme = createTheme({ palette: palette("light") });
const EVAL = "906e2edd-a45c-540d-88ba-96b8012f5ff8";
const SCOPE = {
  project_id: "p1",
  start: "2026-12-13T04:00:00Z",
  end: "2026-12-20T04:00:00Z",
};
const CHANGED = { label: "Tone v4", at: "2026-12-15T10:30:00+00:00" };

const row = (id, headline, metricId = EVAL) => ({
  id,
  status: "completed",
  metric: { type: "eval_metric", id: metricId },
  headline,
});

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname}</div>;
}

const renderLink = () =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={["/topics"]}>
        <Routes>
          <Route
            path="/topics"
            element={
              <EvalChangedLink scope={SCOPE} evalId={EVAL} changed={CHANGED} />
            }
          />
          <Route path="*" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

beforeEach(() => {
  state.rows = [];
  state.canRun = true;
  state.start = vi.fn(async () => ({ id: "new1", status: "pending" }));
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("Why did the eval change?", () => {
  it("opens the saved explanation of the eval's change, starting none", async () => {
    // Newest first: a 7-day run that read the eval as normal, then the
    // saved one that found the change.
    state.rows = [
      row("a224610a", "Not a real change"),
      row("other", "Eval changed: Tone v4", "another-eval"),
      row("384b3832", "Eval changed: Tone v4"),
    ];
    renderLink();
    fireEvent.click(screen.getByTestId("why-eval-changed"));
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toContain("384b3832"),
    );
    expect(state.start).not.toHaveBeenCalled();
  });

  it("without one, starts it over days that hold a week before the change", async () => {
    renderLink();
    fireEvent.click(screen.getByTestId("why-eval-changed"));
    await waitFor(() => expect(state.start).toHaveBeenCalledTimes(1));
    const [body] = state.start.mock.calls[0];
    expect(body).toMatchObject({
      project_id: "p1",
      metric: { type: "eval_metric", id: EVAL },
      start: "2026-12-08T10:30:00.000Z",
      end: "2026-12-20T04:00:00.000Z",
    });
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toContain("new1"),
    );
  });

  it("starts nothing for someone who cannot start runs, and says so", async () => {
    state.canRun = false;
    renderLink();
    fireEvent.click(screen.getByTestId("why-eval-changed"));
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(state.start).not.toHaveBeenCalled();
  });
});

describe("savedEvalChange and the eval's days", () => {
  it("answers only with a finished run that found the eval changed", () => {
    const normal = row("x", "Inside the normal range");
    const running = { ...row("y", "Eval changed: Tone v4"), status: "running" };
    const found = row("z", "Eval changed: Tone v4");
    expect(savedEvalChange([normal, running], EVAL)).toBe(null);
    expect(savedEvalChange([normal, running, found], EVAL)).toBe(found);
    expect(savedEvalChange(null, EVAL)).toBe(null);
  });

  it("keeps the view's days when they already hold a week before", () => {
    const body = evalChangeRequest({
      projectId: "p1",
      evalId: EVAL,
      start: "2026-12-01T00:00:00Z",
      end: "2026-12-20T00:00:00Z",
      changedAt: CHANGED.at,
    });
    expect(body.start).toBe("2026-12-01T00:00:00.000Z");
  });
});
