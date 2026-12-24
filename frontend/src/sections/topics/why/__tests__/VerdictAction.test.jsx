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

import { addIcon } from "@iconify/react";
import axios from "src/utils/axios";
import bundledIcons from "src/components/iconify/offline-icons.json";
import VerdictAction from "../VerdictAction";
import { ACTION } from "../whyApi";

// Restored's check, from the bundled set, so it draws on the first render:
// an icon not yet loaded draws nothing.
addIcon("solar:check-circle-linear", bundledIcons["solar:check-circle-linear"]);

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

describe("Restore", () => {
  const PLAN = {
    template_id: TEMPLATE,
    template_name: "Support",
    cause: { id: VERSION, version: "v2.4", is_default: true },
    restore: { id: "v23-id", version: "v2.3", is_default: false },
  };
  const RESTORE_ACTION = {
    id: ACTION.RESTORE_PROMPT,
    label: "Restore v2.3",
    tip: "Makes v2.3 the default in Prompts",
    plan: PLAN,
    done: false,
  };

  function renderRestore(action, onRestore) {
    const client = new QueryClient();
    return render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <VerdictAction action={action} onRestore={onRestore} />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );
  }

  it("is the primary button and opens its confirmation, reading nothing", async () => {
    const onRestore = vi.fn();
    renderRestore(RESTORE_ACTION, onRestore);
    const button = screen.getByRole("button", { name: "Restore v2.3" });
    expect(button).toHaveClass("MuiButton-contained");
    expect(button).toHaveAttribute("data-action", ACTION.RESTORE_PROMPT);
    fireEvent.mouseOver(button);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Makes v2.3 the default in Prompts",
    );
    fireEvent.click(button);
    expect(onRestore).toHaveBeenCalledTimes(1);
    // Prompts is read by the drawer, not by the button.
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("stays a disabled Restored once the earlier version is the default", async () => {
    const onRestore = vi.fn();
    renderRestore({ ...RESTORE_ACTION, done: true }, onRestore);
    const button = screen.getByRole("button", { name: "Restored v2.3" });
    expect(button).toBeDisabled();
    expect(button.querySelector("svg")).not.toBeNull();
    fireEvent.click(button);
    expect(onRestore).not.toHaveBeenCalled();
    fireEvent.mouseOver(button.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "v2.3 is the default in Prompts",
    );
  });

  it("shows nothing it cannot open", () => {
    renderRestore(RESTORE_ACTION, undefined);
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("Open the new kind of request", () => {
  const TOPIC_ACTION = {
    id: ACTION.OPEN_TOPIC,
    label: "Open Cancel subscription",
    tip: "Opens the topic in Topics, where its fix plan is",
    topic: { lens: "want", topicId: "t9" },
  };
  // The topic is read as its page reads it (no retries here).
  const renderTopic = (projectId) => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/why"]}>
            <Routes>
              <Route
                path="/why"
                element={
                  <VerdictAction action={TOPIC_ACTION} projectId={projectId} />
                }
              />
              <Route
                path="/dashboard/insights/:id/topics/:lens/:topic"
                element={<div>topic page</div>}
              />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );
  };

  beforeEach(() => {
    vi.mocked(axios.get).mockReset();
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { topic: { id: "t9" } } },
    });
  });

  it("opens its topic in Topics", () => {
    renderTopic("p1");
    const link = screen.getByRole("link", { name: "Open Cancel subscription" });
    // The live topic page: a new kind of request may have no report.
    expect(link).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/topics/want/t9?source=live",
    );
    expect(link).toHaveAttribute("data-action", ACTION.OPEN_TOPIC);
    fireEvent.click(link);
    expect(screen.getByText("topic page")).toBeInTheDocument();
  });

  it("shows nothing without the project", () => {
    renderTopic(null);
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("reads the topic it opens, as the topic page reads it", async () => {
    renderTopic("p1");
    await waitFor(() => expect(axios.get).toHaveBeenCalled());
    const [url, config] = vi.mocked(axios.get).mock.calls[0];
    expect(url).toContain("/tracer/topics/t9/");
    expect(config.params.project_id).toBe("p1");
  });

  it("shows nothing once the topic is gone", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 404 });
    renderTopic("p1");
    const name = "Open Cancel subscription";
    await waitFor(() =>
      expect(screen.queryByRole("link", { name })).toBeNull(),
    );
  });
});
