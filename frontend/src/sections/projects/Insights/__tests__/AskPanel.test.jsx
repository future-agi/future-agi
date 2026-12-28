import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({
  askRun: vi.fn(),
  credits: { isSuccess: true, isFetching: false, data: {} },
  snack: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mocks.snack(...args),
}));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => true,
}));
// Questions can be asked here; pricing is covered in InsightsView.test.jsx.
vi.mock("../insightsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  askRun: (...args) => mocks.askRun(...args),
  useActionCredits: () => mocks.credits,
}));
vi.mock("../ActionCreditNote", () => ({ default: () => null }));

import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import AskPanel from "../AskPanel";
import { ReportProvider } from "../reportContext";

const theme = createTheme({ palette: palette("light") });
const RUN = {
  id: "ask-panel-run",
  project_id: "p1",
  unit: "sessions",
  analysed_count: 40,
  result: { totals: { count: 40 } },
};
const REPORT = {
  refIndex: new Map(),
  categoriesById: new Map(),
  colorOf: () => undefined,
  openCategory: vi.fn(),
};

function renderPanel(inHub) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <InsightsHubContext.Provider
          value={{ inHub, projectId: "p1", hasReports: true }}
        >
          <ReportProvider value={REPORT}>
            <AskPanel run={RUN} lens="failures" />
          </ReportProvider>
        </InsightsHubContext.Provider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  globalThis.sessionStorage?.clear();
  mocks.credits = { isSuccess: true, isFetching: false, data: {} };
  vi.clearAllMocks();
});

describe("the suggested questions", () => {
  it("are pills in the hub", () => {
    renderPanel(true);
    expect(
      screen.getByRole("button", { name: "Which users are hit hardest?" }),
    ).toHaveStyle({ borderRadius: "999px" });
  });

  it("keep their corners in Observe", () => {
    renderPanel(false);
    expect(
      screen.getByRole("button", { name: "Which users are hit hardest?" }),
    ).toHaveStyle({ borderRadius: "6px" });
  });

  it("keep their words in a narrow composer, whose row scrolls", () => {
    renderPanel(true);
    const chip = screen.getByRole("button", {
      name: "Which users are hit hardest?",
    });
    // jsdom lays nothing out, so this reads the rules the row is given.
    const css = Array.from(document.querySelectorAll("style[data-emotion]"))
      .map((style) => style.textContent)
      .join("\n");
    const narrow = (el, rule) => {
      const own = [...el.classList]
        .filter((name) => name.startsWith("css-"))
        .map((name) => name.replace(/[^\w-]/g, "\\$&"))
        .join("|");
      return new RegExp(
        `@container \\(max-width: ?639\\.95px\\)\\{\\.(${own})\\{([^}]*;)?${rule}`,
      );
    };
    expect(css).toMatch(narrow(chip, "flex-shrink:0"));
    expect(css).toMatch(narrow(chip.parentElement, "overflow-x:auto"));
    expect(css).toMatch(/container-type:inline-size/);
    // Side by side, each shrinking to fit, where there is room.
    expect(chip).toHaveStyle({ flexShrink: 1 });
  });
});

describe("the composer", () => {
  // As the design's composer says: the answers come from the report alone.
  it("says its answers come from this report only", async () => {
    renderPanel(true);
    fireEvent.mouseOver(
      screen.getByRole("img", { name: "Where answers come from" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Answered from this report only. To check one thing in every session, use the Ask tab.",
    );
  });

  // As New report does: an install that can't answer says why up front.
  it("stays off, saying why, where no question can be answered", () => {
    const reason =
      "Insights couldn't use Future AGI's managed models: they need an Enterprise license.";
    mocks.credits = {
      isSuccess: true,
      isFetching: false,
      data: { setup: { code: "license", message: reason } },
    };
    renderPanel(true);
    expect(screen.getByTestId("ask-setup-problem")).toHaveTextContent(reason);
    expect(
      screen.getByRole("textbox", { name: "Ask about this report" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Which users are hit hardest?" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Ask" })).toBeDisabled();
  });

  it("can be asked where the install can answer", () => {
    renderPanel(true);
    expect(screen.queryByTestId("ask-setup-problem")).toBeNull();
    expect(
      screen.getByRole("textbox", { name: "Ask about this report" }),
    ).not.toBeDisabled();
  });

  it("does not submit on Enter while an IME composition is active", () => {
    renderPanel(false);
    const input = screen.getByRole("textbox", {
      name: "Ask about this report",
    });
    fireEvent.change(input, { target: { value: "しっぱい" } });
    fireEvent.keyDown(input, {
      key: "Enter",
      isComposing: true,
      nativeEvent: { isComposing: true },
    });
    expect(mocks.askRun).not.toHaveBeenCalled();
    expect(input).toHaveValue("しっぱい");
  });

  it("does not submit on Enter when IME keyCode 229 is reported", () => {
    renderPanel(false);
    const input = screen.getByRole("textbox", {
      name: "Ask about this report",
    });
    fireEvent.change(input, { target: { value: "しっぱい" } });
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    expect(mocks.askRun).not.toHaveBeenCalled();
    expect(input).toHaveValue("しっぱい");
  });

  it("submits on Enter once composition has finished", () => {
    mocks.askRun.mockReturnValue(new Promise(() => {}));
    renderPanel(false);
    const input = screen.getByRole("textbox", {
      name: "Ask about this report",
    });
    fireEvent.change(input, { target: { value: "失敗の原因は？" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.askRun).toHaveBeenCalledTimes(1);
    expect(input).toHaveValue("");
  });
});

describe("the thread", () => {
  it("says Thread cleared when it is cleared", () => {
    globalThis.sessionStorage.setItem(
      `insights-ask:${RUN.id}`,
      JSON.stringify([
        {
          id: "t1",
          question: "Which users are hit hardest?",
          status: "error",
          error: "The answer could not be written.",
        },
      ]),
    );
    renderPanel(true);
    fireEvent.click(screen.getByRole("button", { name: "1 answer" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(mocks.snack).toHaveBeenCalledWith("Thread cleared", {
      variant: "success",
    });
    expect(screen.queryByRole("button", { name: "1 answer" })).toBeNull();
  });
});
