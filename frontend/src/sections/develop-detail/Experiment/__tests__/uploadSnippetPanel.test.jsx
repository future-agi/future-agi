import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const state = vi.hoisted(() => ({ prototype: false }));
const actions = vi.hoisted(() => ({
  pending: false,
  simulateUpload: vi.fn(),
}));
const useRunActions = vi.hoisted(() => vi.fn());

vi.mock("src/utils/prototype", async (orig) => ({
  ...(await orig()),
  isPrototypeMode: () => state.prototype,
}));
vi.mock("src/sections/common/Runs/useRunActions", () => ({
  default: useRunActions,
}));

const { default: WaitingForResultsPanel } = await import(
  "../WaitingForResultsPanel"
);
const { default: UploadResultsPopover } = await import(
  "../../ExperimentTab/UploadResultsPopover"
);

beforeEach(() => {
  vi.clearAllMocks();
  useRunActions.mockReturnValue(actions);
});
afterEach(cleanup);

const Location = () => (
  <output data-testid="location">{useLocation().pathname}</output>
);
const wrap = (ui) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        {ui}
        <Location />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const expectNoSimulation = () => {
  expect(screen.queryByRole("button", { name: /simulate/i })).toBeNull();
  expect(screen.queryByTestId("simulate-the-upload")).toBeNull();
  expect(screen.queryByTestId("external-run-simulate")).toBeNull();
  expect(screen.queryByTestId("simulated-tag")).toBeNull();
};

const launched = {
  experimentId: "e1",
  ordinal: 6,
  examples: 2,
  trials: 1,
  runs: [
    {
      run_id: "r1",
      label: "#6A",
      name: "External run",
      target_type: "external",
      status: "WaitingForResults",
    },
  ],
};

describe.each([false, true])("upload controls (prototype=%s)", (prototype) => {
  beforeEach(() => {
    state.prototype = prototype;
  });

  it("renders UploadResultsPopover progress without upload command or simulation control", () => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    const onClose = vi.fn();
    wrap(
      <UploadResultsPopover
        run={{
          experiment_id: "e1",
          run_id: "r1",
          label: "#6A",
          status: "WaitingForResults",
          counts: { total: 4, completed: 1, failed: 0, running: 0, queued: 0 },
        }}
        anchorEl={anchor}
        onClose={onClose}
      />,
    );
    expect(screen.getByText("Upload results for #6A")).toBeTruthy();
    expect(screen.getByText(/rows uploaded/i)).toBeTruthy();
    expect(screen.queryByTestId("upload-snippet")).toBeNull();
    expect(screen.queryByTestId("download-sample-results")).toBeNull();
    expect(document.body.textContent).not.toMatch(
      /curl|pip install|python|npx|futureagi|FI_API_KEY/i,
    );
    expectNoSimulation();
    expect(useRunActions).not.toHaveBeenCalled();
    anchor.remove();
  });

  it("keeps the waiting state and navigation without creating upload actions", () => {
    const onDone = vi.fn();
    wrap(<WaitingForResultsPanel launched={launched} onDone={onDone} />);
    expect(screen.getByText("#6A · External run")).toBeTruthy();
    expect(screen.getByText(/#6A waits for/)).toBeTruthy();
    expect(screen.queryByText(/results received · scoring/)).toBeNull();
    expectNoSimulation();
    expect(useRunActions).not.toHaveBeenCalled();

    fireEvent.click(
      screen.getByRole(
        "button",
        /** @type {import("@testing-library/react").ByRoleOptions} */ ({
          name: "Done",
          exact: true,
        }),
      ),
    );
    expect(onDone).toHaveBeenCalledTimes(1);
    fireEvent.click(
      screen.getByRole(
        "button",
        /** @type {import("@testing-library/react").ByRoleOptions} */ ({
          name: "Open experiment",
          exact: true,
        }),
      ),
    );
    expect(onDone).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("location").textContent).toBe(
      "/dashboard/develop/experiment/e1/data",
    );
    expect(actions.simulateUpload).not.toHaveBeenCalled();
  });
});
