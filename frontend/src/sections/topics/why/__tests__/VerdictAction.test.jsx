import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// The prompt version read goes through the real hook; only the HTTP call
// is stubbed, so a slow or failed answer reaches the button as it would.
vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));

import axios from "src/utils/axios";
import VerdictAction from "../VerdictAction";
import { ACTION } from "../whyApi";

const theme = createTheme({ palette: palette("light") });
const VERSION = "3f1c9a52-0000-4000-8000-000000000024";
const TEMPLATE = "9a0b1c2d-0000-4000-8000-000000000007";
const OPEN = "Open prompt";
const READ = `/model-hub/prompt-history-executions/execution-details/${VERSION}/`;

const OPEN_ACTION = {
  id: ACTION.OPEN_PROMPT,
  label: OPEN,
  tip: "Opens the prompt in Prompts",
  versionId: VERSION,
};

function TemplatePage() {
  const { id } = useParams();
  return <div>{`prompt template ${id}`}</div>;
}

function renderAction(onClicked) {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/why"]}>
          <Routes>
            <Route
              path="/why"
              element={
                <>
                  <div>explanation page</div>
                  <VerdictAction action={OPEN_ACTION} onClicked={onClicked} />
                </>
              }
            />
            <Route
              path="/dashboard/workbench"
              element={<div>prompts list</div>}
            />
            <Route
              path="/dashboard/workbench/create/:id"
              element={<TemplatePage />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
});

describe("The open prompt link", () => {
  it("cannot leave the page before Prompts answers, then opens the cause's template", async () => {
    let answer;
    vi.mocked(axios.get).mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const onClicked = vi.fn();
    renderAction(onClicked);

    const early = screen.getByRole("button", { name: OPEN });
    expect(early).toBeDisabled();
    expect(screen.queryByRole("link", { name: OPEN })).toBeNull();
    fireEvent.click(early);
    expect(screen.getByText("explanation page")).toBeInTheDocument();
    expect(screen.queryByText("prompts list")).toBeNull();
    expect(onClicked).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(READ, expect.anything()),
    );

    await act(async () => {
      answer({
        data: { result: { id: VERSION, original_template: TEMPLATE } },
      });
    });
    const link = await screen.findByRole("link", { name: OPEN });
    expect(link).toHaveAttribute(
      "href",
      `/dashboard/workbench/create/${TEMPLATE}`,
    );
    fireEvent.click(link);
    expect(screen.getByText(`prompt template ${TEMPLATE}`)).toBeInTheDocument();
    expect(onClicked).toHaveBeenCalledWith(ACTION.OPEN_PROMPT);
  });

  it("shows no button once the read fails, and never links to the Prompts list", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 404 });
    renderAction(vi.fn());
    expect(screen.getByRole("button", { name: OPEN })).toBeDisabled();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: OPEN })).toBeNull(),
    );
    expect(screen.queryByRole("link", { name: OPEN })).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("shows no button when Prompts names no template", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { id: VERSION, original_template: null } },
    });
    renderAction(vi.fn());
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: OPEN })).toBeNull(),
    );
    expect(screen.queryByRole("link", { name: OPEN })).toBeNull();
  });
});
