// @vitest-environment jsdom
import React, { useState } from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { SIDE_DRAWER_WIDTHS } from "src/components/side-drawer/SideDrawer";
import ManageExperimentEvalsDrawer from "../ManageExperimentEvalsDrawer";

const mocks = vi.hoisted(() => ({
  put: vi.fn(),
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { put: mocks.put, post: mocks.post },
  endpoints: {
    develop: {
      experiment: { update: (id) => `/experiments/${id}/` },
      eval: {
        runEvals: (id) => `/datasets/${id}/run-evals/`,
        stopEval: (datasetId, evalId) => `/datasets/${datasetId}/stop/${evalId}/`,
      },
    },
  },
}));

vi.mock("react-router", () => ({
  useParams: () => ({ experimentId: "11111111-1111-4111-8111-111111111111" }),
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => mocks.enqueueSnackbar(...args),
}));

vi.mock("@iconify/react", () => ({
  Icon: () => null,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => null,
}));

vi.mock("src/components/show", () => ({
  ShowComponent: ({ condition, children }) => (condition ? children : null),
}));

vi.mock("src/sections/common/EvaluationDrawer/ConfirmRunEvaluations", () => ({
  default: () => null,
}));

vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: () => null,
}));

const originalInnerWidth = window.innerWidth;
const originalMatchMedia = window.matchMedia;

function setViewportWidth(width) {
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: width,
  });
  window.matchMedia = vi.fn().mockImplementation((query) => {
    const maxMatch = /max-width:\s*([\d.]+)px/.exec(query);
    const minMatch = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (!maxMatch || width <= Number(maxMatch[1])) &&
      (!minMatch || width >= Number(minMatch[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  });
  window.history.replaceState({}, "", "/dashboard/experiment/1?datasetId=ds-1");
}

function DrawerHarness({ experimentData }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Manage evals
      </button>
      <ManageExperimentEvalsDrawer
        open={open}
        onClose={() => setOpen(false)}
        allColumns={[{ field: "input", headerName: "Input", dataType: "text" }]}
        refreshGrid={vi.fn()}
        experimentData={experimentData}
        isExperimentDetailLoading={false}
      />
    </>
  );
}

DrawerHarness.propTypes = {
  experimentData: PropTypes.object,
};

function renderHarness(experimentData) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const theme = createTheme();
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <DrawerHarness experimentData={experimentData} />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("ManageExperimentEvalsDrawer 390px viewport and focus management", () => {
  beforeEach(() => {
    mocks.put.mockReset();
    mocks.post.mockReset();
    mocks.enqueueSnackbar.mockReset();
    setViewportWidth(390);
  });

  afterEach(() => {
    cleanup();
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      writable: true,
      value: originalInnerWidth,
    });
    window.matchMedia = originalMatchMedia;
  });

  it("renders inside shared sm SideDrawer clamped to 100vw on a 390px viewport and restores focus on close", async () => {
    renderHarness({
      id: "11111111-1111-4111-8111-111111111111",
      userEvalMetrics: [
        {
          id: "22222222-2222-4222-8222-222222222222",
          templateId: "tpl-1",
          name: "Accuracy",
          evalTemplateName: "Accuracy",
          model: "gpt-4o",
          config: { mapping: { output: "output" } },
        },
      ],
    });

    const trigger = screen.getByRole("button", { name: "Manage evals" });
    trigger.focus();
    expect(trigger).toHaveFocus();
    fireEvent.click(trigger);

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveAttribute("aria-modal", "true");

    const styles = window.getComputedStyle(dialog);
    expect(styles.width).toBe(`${SIDE_DRAWER_WIDTHS.sm}px`);
    expect(styles.maxWidth).toBe("100vw");

    expect(
      screen.getByRole("button", { name: "Add Evaluations" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Accuracy")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Run Evaluations" }),
    ).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(trigger).toHaveFocus();
    });
  });

  it("renders empty state and primary CTA cleanly on a 390px viewport", async () => {
    renderHarness({
      id: "11111111-1111-4111-8111-111111111111",
      userEvalMetrics: [],
    });

    fireEvent.click(screen.getByRole("button", { name: "Manage evals" }));

    expect(await screen.findByRole("dialog")).toHaveAttribute(
      "aria-modal",
      "true",
    );
    expect(screen.getByText("No evaluations added")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Add Evaluations" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Run Evaluations" }),
    ).toBeDisabled();
  });
});
