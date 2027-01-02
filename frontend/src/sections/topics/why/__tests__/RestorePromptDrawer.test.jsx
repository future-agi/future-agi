import React from "react";
import {
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { paths } from "src/routes/paths";
import { palette } from "src/theme/palette";

// Only the transport is mocked: the path goes through the real apiPath.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { Events, trackEvent } from "src/utils/Mixpanel";
import RestorePromptDrawer from "../RestorePromptDrawer";
import {
  restoreElsewhere,
  restoreRow,
  useCanEditPrompts,
} from "../restorePlan";
import { countWords, whyKeys } from "../whyApi";
import { PROMPT_EVENT, explanation } from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const TEMPLATE = "9a0b1c2d-0000-4000-8000-000000000007";
const EARLIER = "9a8b7c6d-0000-4000-8000-000000000023";
const CAUSE = "3f1c9a52-0000-4000-8000-000000000024";
const PLAN = {
  template_id: TEMPLATE,
  template_name: "Support",
  cause: { id: CAUSE, version: "v2.4", is_default: true },
  restore: { id: EARLIER, version: "v2.3", is_default: false },
};

// Where the page is, so a link the toast follows can be read.
function Where() {
  return <span data-testid="where">{useLocation().pathname}</span>;
}

function renderDrawer({ onClose = vi.fn(), onRestored = vi.fn() } = {}) {
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/why"]}>
          <Where />
          <RestorePromptDrawer
            open
            onClose={onClose}
            plan={PLAN}
            explanation={explanation()}
            projectId="p1"
            onRestored={onRestored}
          />
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { onClose, onRestored, invalidate };
}

const drawer = () => screen.getByRole("dialog", { name: "Restore v2.3" });

beforeEach(() => {
  vi.mocked(axios.post).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
  vi.mocked(trackEvent).mockClear();
});

describe("Restore's confirmation", () => {
  it("names the version, where it lands, and what it leaves alone", async () => {
    renderDrawer();
    const panel = drawer();
    expect(
      within(panel).getByRole("heading", { name: "Restore v2.3" }),
    ).toBeInTheDocument();
    expect(
      within(panel).getByText("Lands in Prompts › Support"),
    ).toBeInTheDocument();
    const only = within(panel).getByTestId("why-restore-new-only");
    expect(only).toHaveTextContent(/^New sessions only$/);
    fireEvent.mouseOver(only);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Past sessions stay as they are.",
    );
    expect(
      within(panel).getByText(
        "v2.3 becomes the default. Label-pinned versions stay.",
      ),
    ).toBeInTheDocument();
    // The level now, and the one the sessions without the change held.
    const row = within(panel).getByTestId("why-restore-row");
    expect(row).toHaveTextContent("Task completion");
    expect(row).toHaveTextContent("61% → ~91%");
    expect(within(panel).getByText("After restoring")).toBeInTheDocument();
    for (const name of ["Cancel", "Restore v2.3"]) {
      const button = within(panel).getByRole("button", { name });
      expect(countWords(button.textContent)).toBeLessThanOrEqual(3);
    }
    expect(
      within(panel).getByRole("button", { name: "Restore v2.3" }),
    ).toHaveClass("MuiButton-contained");
  });

  it("makes the earlier version the default in Prompts, then says so", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: EARLIER, is_default: true } },
    });
    const { onClose, onRestored, invalidate } = renderDrawer();
    fireEvent.click(
      within(drawer()).getByRole("button", { name: "Restore v2.3" }),
    );
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(axios.post).toHaveBeenCalledWith(
      `/model-hub/prompt-templates/${TEMPLATE}/set_default/`,
      { version_id: EARLIER },
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Restored v2.3 in Prompts",
      expect.objectContaining({ variant: "success" }),
    );
    // The toast opens the prompt it changed.
    const [, options] = vi.mocked(enqueueSnackbar).mock.calls.at(-1);
    render(options.action());
    fireEvent.click(screen.getByRole("button", { name: "Open in Prompts" }));
    expect(screen.getByTestId("where")).toHaveTextContent(
      `${paths.dashboard.workbench}/create/${TEMPLATE}`,
    );
    expect(onRestored).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: whyKeys.promptVersion(EARLIER),
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: whyKeys.promptVersion(CAUSE),
    });
    // Ids and fixed words only.
    expect(
      vi
        .mocked(trackEvent)
        .mock.calls.filter(([name]) => name === Events.whyActionClicked),
    ).toEqual([
      [
        Events.whyActionClicked,
        {
          project_id: "p1",
          explanation_id: "e1",
          action: "restore_prompt",
          verdict_kind: "cause",
        },
      ],
    ]);
  });

  it("stays open and says why when Prompts refuses", async () => {
    vi.mocked(axios.post).mockRejectedValue({ statusCode: 400 });
    const { onClose, onRestored } = renderDrawer();
    fireEvent.click(
      within(drawer()).getByRole("button", { name: "Restore v2.3" }),
    );
    expect(await screen.findByTestId("why-restore-error")).toHaveTextContent(
      "Couldn't restore v2.3.",
    );
    expect(onClose).not.toHaveBeenCalled();
    expect(onRestored).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(drawer()).toBeInTheDocument();
  });

  it("sends nothing on Cancel", () => {
    const { onClose } = renderDrawer();
    fireEvent.click(within(drawer()).getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("The row after restoring", () => {
  it("is left out without a level for the sessions without the change", () => {
    const saved = explanation({ result: { comparisons: {} } });
    expect(restoreRow(saved)).toBeNull();
  });

  it("names a topic's number by its topic", () => {
    const base = explanation();
    const metric = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "t1",
      lens: "want",
      name: "Refund status",
    };
    const saved = explanation({ request: { ...base.request, metric } });
    expect(restoreRow(saved)).toEqual({
      name: "Refund status",
      text: "61% → ~91%",
    });
    expect(saved.result.comparisons[PROMPT_EVENT].without.value).toBe(91);
  });
});

describe("Where else restoring lands", () => {
  // The cause's comparison names the other topics its sessions ran in.
  const withElsewhere = () => {
    const base = explanation();
    const metric = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "t1",
      lens: "want",
      name: "Refund status",
      higher_is_better: true,
    };
    const cause = base.result.comparisons[PROMPT_EVENT];
    return explanation({
      request: { ...base.request, metric },
      result: {
        comparisons: {
          [PROMPT_EVENT]: {
            ...cause,
            elsewhere: [
              { name: "Order status", change: 1.3, gap: -4.1, n_with: 60 },
              { name: "Track an order", change: -0.2, gap: 0.5, n_with: 40 },
            ],
          },
        },
      },
    });
  };

  it("reads each topic's move and the net", () => {
    const found = restoreElsewhere(withElsewhere());
    expect(found.rows).toEqual([
      {
        name: "Order status",
        chip: "↑1.3",
        worse: false,
        tip: "+1.3 points after restoring",
      },
      { name: "Track an order", chip: null, worse: null, tip: "No change" },
    ]);
    expect(found.net).toBe("Refund status back near 91%, Order status ↑1.3");
    expect(restoreElsewhere(explanation())).toBeNull();
  });

  it("shows them under the row after restoring", () => {
    const client = new QueryClient();
    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/why"]}>
            <RestorePromptDrawer
              open
              onClose={vi.fn()}
              plan={PLAN}
              explanation={withElsewhere()}
              projectId="p1"
            />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );
    const rows = within(drawer()).getAllByTestId("why-restore-elsewhere");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Order status↑1.3",
      "Track an order–",
    ]);
    expect(within(drawer()).getByTestId("why-restore-net")).toHaveTextContent(
      "Net: Refund status back near 91%, Order status ↑1.3",
    );
  });
});

describe("Who may restore", () => {
  const roleOf = (role) =>
    renderHook(() => useCanEditPrompts(), {
      wrapper: ({ children }) => (
        <AuthContext.Provider value={{ authenticated: true, role }}>
          {children}
        </AuthContext.Provider>
      ),
    }).result.current;

  it("is anyone Prompts lets change a prompt", () => {
    expect(roleOf("Member")).toBe(true);
    expect(roleOf("workspace_member")).toBe(true);
    expect(roleOf("Viewer")).toBe(false);
    expect(roleOf("workspace_viewer")).toBe(false);
  });
});
