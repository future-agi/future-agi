import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  contracted: true,
  role: "workspace_member",
  deployment: { isCloud: false },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/api/contracts/api-surface", async (importOriginal) => ({
  ...(await importOriginal()),
  apiPath: (template) => {
    if (!state.contracted) {
      throw new Error(`API path is not in generated contract: ${template}`);
    }
    return template;
  },
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: state.role }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => state.deployment,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import axios from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { setInsightsHubOverride } from "../../insightsHubFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import WhyListPage from "../WhyListPage";

const theme = createTheme({ palette: palette("light") });
const PATH = "/tracer/why/explanations/";
const URL = "/dashboard/insights/p1/reports/why";

const row = (overrides = {}) => ({
  id: "e1",
  project_id: "p1",
  status: "completed",
  stage: "done",
  metric: { type: "system_metric", id: "error_rate" },
  label: "error rate",
  window: {},
  headline: "Prompt v2.4 · 30 of 31 points",
  family: "agent",
  confidence: "likely",
  truth_status: "still_true",
  truth_checked_at: null,
  recovered_at: null,
  snapshot_at: "2026-12-02T00:00:00+00:00",
  created_at: "2026-12-01T23:50:00+00:00",
  ...overrides,
});

// Two error-rate explanations, on different windows.
const NOV_18 = {
  start: "2026-11-18T00:00:00+00:00",
  end: "2026-12-02T00:00:00+00:00",
  bucket: "hour",
};
const NOV_21 = {
  start: "2026-11-21T00:00:00+00:00",
  end: "2026-12-05T00:00:00+00:00",
  bucket: "hour",
};

const ROWS = [
  row({ id: "a", window: NOV_18 }),
  row({
    id: "b",
    family: "noise",
    headline: "Not a real change",
    label: "cost",
    metric: { type: "system_metric", id: "cost" },
  }),
  row({
    id: "c",
    family: "users",
    window: NOV_21,
    truth_status: "recovered",
    recovered_at: "2026-12-03T05:00:00+00:00",
  }),
  row({
    id: "d",
    status: "running",
    headline: null,
    family: null,
    confidence: null,
    snapshot_at: null,
  }),
];

const listed = (rows) =>
  vi.mocked(axios.get).mockResolvedValue({
    data: { status: true, result: { explanations: rows } },
  });

function ExplainerProbe() {
  const { explanationId } = useParams();
  return <div>explainer page {explanationId}</div>;
}

function renderPage(url = URL) {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports/why"
              element={<WhyListPage />}
            />
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<ExplainerProbe />}
            />
            <Route path="/404" element={<div>not found page</div>} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

const groupHeadings = () =>
  screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
const groupOf = (title) => screen.getByRole("region", { name: title });
const rowsIn = (title) => within(groupOf(title)).getAllByTestId("why-list-row");

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  state.contracted = true;
  state.role = "workspace_member";
  state.deployment = { isCloud: false };
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
  listed(ROWS);
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("The list of change explanations", () => {
  it("reads the project's explanations", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    expect(axios.get).toHaveBeenCalledWith(PATH, {
      params: { project_id: "p1" },
      signal: expect.anything(),
    });
  });

  it("groups them: moved your numbers, not a real change, in progress or failed", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    expect(groupHeadings()).toEqual([
      "Moved your numbers",
      "Not a real change",
      "In progress or failed",
    ]);
    expect(rowsIn("Moved your numbers")).toHaveLength(2);
    expect(rowsIn("Not a real change")).toHaveLength(1);
    expect(rowsIn("In progress or failed")).toHaveLength(1);
    // Changes that moved nothing are not in this list, so no heading
    // promises them.
    expect(screen.queryByText("Changed, no effect")).toBeNull();
  });

  it("names each row by its question, and opens its explanation", async () => {
    renderPage();
    const [first] = await screen.findAllByTestId("why-list-row");
    expect(first).toHaveTextContent("Why did error rate change?");
    expect(within(first).getByTestId("why-row-family")).toHaveTextContent(
      /^Your agent changed$/,
    );
    expect(within(first).getByTestId("why-row-line")).toHaveTextContent(
      /^Prompt v2\.4 · 30 of 31 points$/,
    );
    expect(within(first).getByTestId("why-row-confidence")).toHaveTextContent(
      /^Likely$/,
    );
    expect(first).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports/why/a",
    );
    fireEvent.click(first);
    expect(await screen.findByText("explainer page a")).toBeInTheDocument();
  });

  it("tells two explanations of one measure apart by their window", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [first, second] = rowsIn("Moved your numbers");
    expect(first).toHaveTextContent("Why did error rate change?");
    expect(second).toHaveTextContent("Why did error rate change?");
    expect(within(first).getByTestId("why-row-window")).toHaveTextContent(
      /^Nov 18 – Dec 1$/,
    );
    expect(within(second).getByTestId("why-row-window")).toHaveTextContent(
      /^Nov 21 – Dec 4$/,
    );
  });

  it("keeps the answer line to ten words, with how sure as a chip", async () => {
    const headline = "one two three four five six seven eight nine ten";
    listed([row({ id: "w", headline, confidence: "timing_only" })]);
    renderPage();
    const [only] = await screen.findAllByTestId("why-list-row");
    const line = within(only).getByTestId("why-row-line");
    expect(line.textContent.split(/\s+/).length).toBeLessThanOrEqual(10);
    expect(line).toHaveTextContent(headline);
    expect(within(only).getByTestId("why-row-confidence")).toHaveTextContent(
      "Only timing so far",
    );
  });

  it("shows no chip for very likely", async () => {
    listed([row({ id: "v", confidence: "very_likely" })]);
    renderPage();
    const [only] = await screen.findAllByTestId("why-list-row");
    expect(within(only).queryByTestId("why-row-confidence")).toBeNull();
  });

  it("says when a saved snapshot's numbers are from", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [saved] = rowsIn("Moved your numbers");
    expect(within(saved).getByTestId("why-row-as-of")).toHaveTextContent(
      "Numbers as of Dec 2, 00:00 UTC",
    );
  });

  it("keeps the date in each row link's name", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const moved = groupOf("Moved your numbers");
    expect(
      within(moved).getAllByRole("link", {
        name: /Numbers as of Dec 2, 00:00 UTC/,
      }),
    ).toHaveLength(2);
  });

  it("marks a change that has recovered since it was saved", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [still, recovered] = rowsIn("Moved your numbers");
    expect(within(still).queryByTestId("why-row-recovered")).toBeNull();
    expect(
      within(recovered).getByTestId("why-row-recovered"),
    ).toHaveTextContent("Recovered on Dec 3");
  });

  it("says a saved change is still true", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [still, recovered] = rowsIn("Moved your numbers");
    expect(within(still).getByTestId("why-row-still-true")).toHaveTextContent(
      "Still true",
    );
    expect(within(recovered).queryByTestId("why-row-still-true")).toBeNull();
    const [noise] = rowsIn("Not a real change");
    expect(within(noise).queryByTestId("why-row-still-true")).toBeNull();
  });

  it("does not repeat its group's title on a noise row", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [noise] = rowsIn("Not a real change");
    expect(noise).toHaveTextContent("Why did cost change?");
    expect(noise).not.toHaveTextContent("Not a real change");
  });

  it("shows a run still working by its state, with no date", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [working] = rowsIn("In progress or failed");
    expect(working).toHaveTextContent("Running");
    expect(within(working).queryByTestId("why-row-as-of")).toBeNull();
  });

  it("shows rows with every field missing without making anything up", async () => {
    listed([{ id: "x" }, { id: null }, null]);
    renderPage();
    const rows = await screen.findAllByTestId("why-list-row");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent(/^Why did this number change\?$/);
  });

  it("offers one primary action, Save explanation, in the header", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    expect(
      screen.getAllByRole("button", { name: "Save explanation" }),
    ).toHaveLength(1);
  });
});

describe("A full list", () => {
  const many = (n) => Array.from({ length: n }, (_, i) => row({ id: `r${i}` }));

  it("says nothing about a cap below the newest 50", async () => {
    listed(many(49));
    renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(49);
    expect(screen.queryByTestId("why-list-cap")).toBeNull();
  });

  it("says it shows only the newest 50 when the server lists 50", async () => {
    listed(many(50));
    renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(50);
    expect(screen.getByTestId("why-list-cap")).toHaveTextContent(
      /^Showing the newest 50$/,
    );
  });
});

describe("An empty list", () => {
  it("says so, and puts Save explanation in the empty state only", async () => {
    listed([]);
    renderPage();
    expect(
      await screen.findByRole("heading", {
        name: "No change explanations yet",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Save one to see why a number moved."),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Save explanation" }),
    ).toHaveLength(1);
    expect(screen.queryByRole("heading", { level: 3 })).toBeNull();
  });
});

describe("Saving an explanation", () => {
  it("starts one on the measure and window, then opens it", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: { id: "e9", status: "pending" } },
    });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    fireEvent.click(screen.getByRole("button", { name: "Save explanation" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("combobox", { name: /Measure/ }),
    ).toHaveTextContent("Error rate");
    expect(
      within(dialog).getByRole("combobox", { name: /Window/ }),
    ).toHaveTextContent("Last 14 days");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await screen.findByText("explainer page e9")).toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledWith(PATH, {
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: expect.any(String),
      end: expect.any(String),
      bucket: "hour",
    });
    const { start, end } = vi.mocked(axios.post).mock.calls[0][1];
    expect(Date.parse(end) - Date.parse(start)).toBe(14 * 24 * 3600 * 1000);
    // The run has only started, so the toast says so.
    expect(enqueueSnackbar).toHaveBeenCalledWith("Explanation started", {
      variant: "success",
    });
  });

  it("starts one on the measure and window picked in the dialog", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: { id: "e9", status: "pending" } },
    });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    fireEvent.click(screen.getByRole("button", { name: "Save explanation" }));
    const dialog = await screen.findByRole("dialog");
    // Taken before a menu opens: an open menu hides the dialog from roles.
    const measure = within(dialog).getByRole("combobox", { name: /Measure/ });
    const span = within(dialog).getByRole("combobox", { name: /Window/ });
    const save = within(dialog).getByRole("button", { name: "Save" });
    fireEvent.mouseDown(measure);
    fireEvent.click(await screen.findByRole("option", { name: "Cost" }));
    fireEvent.mouseDown(span);
    fireEvent.click(await screen.findByRole("option", { name: "Last 7 days" }));
    await waitFor(() => expect(measure).toHaveTextContent("Cost"));
    expect(span).toHaveTextContent("Last 7 days");
    fireEvent.click(save);
    expect(await screen.findByText("explainer page e9")).toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledTimes(1);
    const [path, body] = vi.mocked(axios.post).mock.calls[0];
    expect(path).toBe(PATH);
    expect(body).toMatchObject({
      project_id: "p1",
      metric: { type: "system_metric", id: "cost" },
      bucket: "hour",
    });
    expect(Date.parse(body.end) - Date.parse(body.start)).toBe(
      7 * 24 * 3600 * 1000,
    );
  });

  it("says the start failed when the server sends no explanation back", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: null },
    });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    fireEvent.click(screen.getByRole("button", { name: "Save explanation" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await within(dialog).findByTestId("why-save-error"),
    ).toHaveTextContent("The explanation could not be started.");
    expect(screen.queryByText(/explainer page/)).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("says the start failed when the request fails without a reason", async () => {
    vi.mocked(axios.post).mockRejectedValue({ statusCode: 400 });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    fireEvent.click(screen.getByRole("button", { name: "Save explanation" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await within(dialog).findByTestId("why-save-error"),
    ).toHaveTextContent("The explanation could not be started.");
    expect(screen.queryByText(/explainer page/)).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("says why a start was refused, and stays on the list", async () => {
    vi.mocked(axios.post).mockRejectedValue({
      statusCode: 429,
      result: "Too many explanations this hour. Try again later.",
    });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    fireEvent.click(screen.getByRole("button", { name: "Save explanation" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await within(dialog).findByTestId("why-save-error"),
    ).toHaveTextContent("Too many explanations this hour. Try again later.");
    expect(screen.queryByText(/explainer page/)).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("shows an error, not a crash, while the start path is not contracted", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    state.contracted = false;
    fireEvent.click(screen.getByRole("button", { name: "Save explanation" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await within(dialog).findByTestId("why-save-error"),
    ).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("A Viewer", () => {
  beforeEach(() => {
    state.role = "workspace_viewer";
  });

  it("cannot save an explanation, and is told why", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const save = screen.getByRole("button", { name: "Save explanation" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
    fireEvent.mouseOver(screen.getByTestId("why-save-locked"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Viewers can read results but can't start runs.",
    );
  });

  it("keeps the button's name on the focusable wrapper", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    // The reason describes the wrapper; it does not rename it.
    expect(screen.getByTestId("why-save-locked")).not.toHaveAttribute(
      "aria-label",
    );
  });

  it("cannot save one from the empty state either, and is not asked to", async () => {
    listed([]);
    renderPage();
    await screen.findByRole("heading", { name: "No change explanations yet" });
    expect(
      screen.getByRole("button", { name: "Save explanation" }),
    ).toBeDisabled();
    expect(
      screen.getByText("None saved in this project yet."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Save one to see why a number moved."),
    ).toBeNull();
  });

  it("can still read the list", async () => {
    renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(4);
  });
});

describe("States", () => {
  // ErrorState draws its title as text, not as a heading.
  it.each([
    ["loading", () => screen.getByRole("progressbar")],
    ["error", () => screen.getByText("Could not load change explanations")],
    [
      "empty",
      () => screen.getByRole("heading", { name: "No change explanations yet" }),
    ],
  ])("previews ?state=%s without reading", (preview, find) => {
    renderPage(`${URL}?state=${preview}`);
    expect(find()).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("shows the error, not a crash, while the list path is not contracted", async () => {
    state.contracted = false;
    renderPage();
    expect(
      await screen.findByText("Could not load change explanations"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("keeps the rows when a later read fails, and offers a retry", async () => {
    vi.mocked(axios.get)
      .mockResolvedValueOnce({
        data: { status: true, result: { explanations: ROWS } },
      })
      .mockRejectedValue({ statusCode: 500 });
    const { client } = renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(4);
    await act(async () => {
      await client.refetchQueries();
    });
    expect(await screen.findByTestId("why-list-stale")).toHaveTextContent(
      "Could not refresh this list",
    );
    expect(screen.getAllByTestId("why-list-row")).toHaveLength(4);
    expect(screen.queryByText("Could not load change explanations")).toBeNull();
    expect(
      within(screen.getByTestId("why-list-stale")).getByRole("button", {
        name: "Retry",
      }),
    ).toBeInTheDocument();
  });

  it("drops the rows when a later read says the project is gone", async () => {
    vi.mocked(axios.get)
      .mockResolvedValueOnce({
        data: { status: true, result: { explanations: ROWS } },
      })
      .mockRejectedValue({ statusCode: 403 });
    const { client } = renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(4);
    await act(async () => {
      await client.refetchQueries();
    });
    expect(
      await screen.findByText(
        "This project doesn't exist or you don't have access",
      ),
    ).toBeInTheDocument();
    expect(screen.queryAllByTestId("why-list-row")).toHaveLength(0);
    expect(screen.queryByTestId("why-list-stale")).toBeNull();
  });

  it("keeps the empty state when a later read fails, with the note", async () => {
    vi.mocked(axios.get)
      .mockResolvedValueOnce({
        data: { status: true, result: { explanations: [] } },
      })
      .mockRejectedValue({ statusCode: 500 });
    const { client } = renderPage();
    await screen.findByRole("heading", { name: "No change explanations yet" });
    await act(async () => {
      await client.refetchQueries();
    });
    expect(await screen.findByTestId("why-list-stale")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "No change explanations yet" }),
    ).toBeInTheDocument();
  });

  it.each([
    [404, "This project doesn't exist or you don't have access"],
    [403, "This project doesn't exist or you don't have access"],
    [402, "Insights is not in your organization's plan or license"],
  ])("explains a read refused with %s, with no retry", async (code, title) => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: code });
    renderPage();
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("goes to the 404 when the flag is off", async () => {
    setWhyExplainerOverride(false);
    renderPage();
    expect(await screen.findByText("not found page")).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });
});
