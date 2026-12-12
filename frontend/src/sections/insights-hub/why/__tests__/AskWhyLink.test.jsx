import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const licence = vi.hoisted(() => ({ insights: true }));

// Only the transport is mocked: paths go through the real apiPath, which
// refuses one the generated contract does not list.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({
    allowed: licence.insights,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
}));

import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { setInsightsHubOverride } from "../../insightsHubFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import AskWhyLink from "../AskWhyLink";
import {
  MAX_WINDOW_HOURS,
  askExplanationRequest,
  explanationRequest,
} from "../whyApi";

const theme = createTheme({ palette: palette("light") });
const HOUR = 60 * 60 * 1000;
const FROM = Date.parse("2026-11-25T08:20:00Z");
const TO = Date.parse("2026-12-01T17:05:00Z");
const AT = Date.parse("2026-11-28T00:00:00Z");
const METRIC = {
  type: "ask_answer",
  task_id: "t1",
  config_id: "c1",
  label: "No",
};
const BODY = {
  project_id: "p1",
  metric: METRIC,
  start: "2026-11-25T08:00:00.000Z",
  end: "2026-12-01T18:00:00.000Z",
  bucket: "hour",
  // The step the Ask page found: the explainer reads the change across it.
  split_at: "2026-11-28T00:00:00.000Z",
};

function Opened() {
  const { pathname, state } = useLocation();
  return <div>{`opened ${pathname} from ${state?.from}`}</div>;
}

const opened = (id) =>
  `opened /dashboard/insights/p1/reports/why/${id} from ask`;

function renderLink(props = {}, role = "Member") {
  return render(
    <ThemeProvider theme={theme}>
      <AuthContext.Provider value={{ authenticated: true, role }}>
        <MemoryRouter initialEntries={["/ask"]}>
          <Routes>
            <Route
              path="/ask"
              element={
                <AskWhyLink
                  projectId="p1"
                  taskId="t1"
                  configId="c1"
                  answer="No"
                  from={FROM}
                  to={TO}
                  at={AT}
                  label="Why did “No” rise?"
                  {...props}
                />
              }
            />
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<Opened />}
            />
          </Routes>
        </MemoryRouter>
      </AuthContext.Provider>
    </ThemeProvider>,
  );
}

const link = () => screen.getByRole("button", { name: "Why did “No” rise?" });

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  licence.insights = true;
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("AskWhyLink", () => {
  it("starts an explanation of the answer's share and opens it from Ask", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e2", status: "pending" } },
    });
    renderLink();
    fireEvent.click(link());
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/explanations/", BODY);
    expect(axios.get).not.toHaveBeenCalled();
    expect(await screen.findByText(opened("e2"))).toBeInTheDocument();
  });

  it("opens the same explanation while it is still running", async () => {
    // The server answers the same question with the run it already has.
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e5", status: "running" } },
    });
    renderLink();
    fireEvent.click(link());
    expect(await screen.findByText(opened("e5"))).toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledTimes(1);
  });

  it("says so when the explanation can't start", async () => {
    vi.mocked(axios.post).mockRejectedValue(new Error("Network Error"));
    renderLink();
    fireEvent.click(link());
    // The request reached the transport: the toast is the server's refusal,
    // not a path the client could not resolve.
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/explanations/", BODY);
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(/^opened/)).toBeNull();
  });

  it("is hidden with the explainer off", () => {
    setWhyExplainerOverride(false);
    renderLink();
    expect(screen.queryByRole("button")).toBeNull();
    setWhyExplainerOverride(true);
    setInsightsHubOverride(false);
    renderLink();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("is hidden without a run to explain", () => {
    renderLink({ taskId: undefined });
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("is hidden from a viewer, who can't start an explanation", () => {
    renderLink({}, "Viewer");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("is hidden without the Insights licence, so Ask starts nothing it would refuse", () => {
    licence.insights = false;
    renderLink();
    expect(screen.queryByRole("button")).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("askExplanationRequest", () => {
  it("asks for the run's window in whole hours", () => {
    expect(
      askExplanationRequest({
        projectId: "p1",
        taskId: "t1",
        configId: "c1",
        answer: "No",
        from: FROM,
        to: TO,
        at: AT,
      }),
    ).toEqual(BODY);
  });

  it("keeps a long run to the 42 days around the step", () => {
    const from = Date.parse("2026-08-01T00:00:00Z");
    const to = Date.parse("2026-12-01T00:00:00Z");
    const at = Date.parse("2026-10-01T00:00:00Z");
    const body = askExplanationRequest({
      projectId: "p1",
      taskId: "t1",
      configId: "c1",
      answer: "No",
      from,
      to,
      at,
    });
    const start = Date.parse(body.start);
    const end = Date.parse(body.end);
    expect((end - start) / HOUR).toBe(MAX_WINDOW_HOURS);
    expect(start).toBeLessThan(at);
    expect(end).toBeGreaterThan(at);
    expect(start).toBeGreaterThanOrEqual(from);
    expect(end).toBeLessThanOrEqual(to);
  });
});

describe("Asking an Ask explanation again", () => {
  it("keeps the run, question, answer and the step's time", () => {
    const body = explanationRequest({
      project_id: "p1",
      request: {
        metric: METRIC,
        window: { start: BODY.start, end: BODY.end, bucket: "hour" },
        split_at: BODY.split_at,
      },
    });
    expect(body).toEqual(BODY);
  });
});
