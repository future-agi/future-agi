import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockQueryState = {
  data: undefined,
  isLoading: false,
  isError: false,
  error: null,
};

vi.mock("src/api/develop/dataset-access", () => ({
  useDatasetAccessQuery: () => mockQueryState,
  resolveDatasetAccessRoute: () => null,
}));

import AccessSection from "../AccessSection";
import DatasetAccessGate from "../DatasetAccessGate";
import useDatasetAccess from "../useDatasetAccess";

function HookProbe({ datasetId }) {
  const state = useDatasetAccess(datasetId);
  return (
    <div>
      <span data-testid="hook-status">{state.status}</span>
      <span data-testid="hook-unavailable">{String(state.unavailable)}</span>
      <span data-testid="hook-can-view">{String(state.can.view)}</span>
    </div>
  );
}

HookProbe.propTypes = {
  datasetId: PropTypes.string,
};

function wrap(node) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>;
}

describe("Dataset access unavailable permission state (fail-closed, never null)", () => {
  beforeEach(() => {
    mockQueryState.data = undefined;
    mockQueryState.isLoading = false;
    mockQueryState.isError = false;
    mockQueryState.error = null;
  });

  it("useDatasetAccess defaults to fail-closed DENIED with status='unavailable' when route is unconfigured", () => {
    render(wrap(<HookProbe datasetId="ds-1" />));
    expect(screen.getByTestId("hook-status").textContent).toBe("unavailable");
    expect(screen.getByTestId("hook-unavailable").textContent).toBe("true");
    expect(screen.getByTestId("hook-can-view").textContent).toBe("false");
  });

  it("AccessSection renders an explicit unavailable Alert instead of returning null", () => {
    render(wrap(<AccessSection datasetId="ds-1" />));
    const notice = screen.getByTestId("access-section-unavailable");
    expect(notice).toBeTruthy();
    expect(notice.textContent).toMatch(/unavailable/i);
  });

  it("DatasetAccessGate consumes useDatasetAccess and renders explicit unavailable, denied, and ready states", () => {
    const { rerender } = render(
      wrap(
        <DatasetAccessGate datasetId="ds-1" permission="view">
          <div data-testid="protected-content">Secret Dataset</div>
        </DatasetAccessGate>,
      ),
    );
    expect(screen.getByTestId("dataset-access-gate-unavailable")).toBeTruthy();
    expect(screen.queryByTestId("protected-content")).toBeNull();

    // Denied when permissions explicitly forbid view
    mockQueryState.data = { me: { perms: { view: false } } };
    rerender(
      wrap(
        <DatasetAccessGate datasetId="ds-1" permission="view">
          <div data-testid="protected-content">Secret Dataset</div>
        </DatasetAccessGate>,
      ),
    );
    expect(screen.getByTestId("dataset-access-gate-denied")).toBeTruthy();
    expect(screen.queryByTestId("protected-content")).toBeNull();

    // Renders children only when permission is explicitly granted
    mockQueryState.data = { me: { perms: { view: true } } };
    rerender(
      wrap(
        <DatasetAccessGate datasetId="ds-1" permission="view">
          <div data-testid="protected-content">Secret Dataset</div>
        </DatasetAccessGate>,
      ),
    );
    expect(screen.getByTestId("protected-content")).toBeTruthy();
  });
});
