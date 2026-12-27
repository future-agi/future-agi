import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import EvalAlertsTab, {
  buildEvalAlertCreateUrl,
  filterAlertsForEval,
} from "../EvalAlertsTab";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  get: vi.fn(),
}));

vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    project: {
      getMonitorList: () => "/tracer/user-alerts/list_monitors/",
    },
  },
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

describe("EvalAlertsTab helpers", () => {
  it("builds alert creation URL pre-filled with evaluation_metrics and template name", () => {
    expect(buildEvalAlertCreateUrl("Tone Check")).toBe(
      "/dashboard/alerts?create=1&metric_type=evaluation_metrics&metric=Tone+Check",
    );
  });

  it("filters monitors matching exact eval name or choice-threshold suffix", () => {
    const monitors = [
      { id: "1", name: "A1", metric_type: "Tone Check" },
      { id: "2", name: "A2", metric_type: "tone check (Failed)" },
      { id: "3", name: "A3", metric_type: "Tone Check Extra" },
      { id: "4", name: "A4", metric_type: "Latency" },
    ];
    expect(
      filterAlertsForEval(monitors, "Tone Check").map((m) => m.id),
    ).toEqual(["1", "2"]);
  });
});

describe("EvalAlertsTab component", () => {
  beforeEach(() => {
    mocks.navigate.mockReset();
    mocks.get.mockReset();
  });

  it("forwards AbortSignal, renders matching alerts, and shows truncation notice when capped", async () => {
    mocks.get.mockResolvedValue({
      data: {
        result: {
          table: [
            {
              id: "m-1",
              name: "Tone drop alert",
              metric_type: "Tone Check (Failed)",
              status: "triggered",
              no_of_alerts: 3,
              last_triggered: null,
              is_mute: false,
            },
            {
              id: "m-2",
              name: "Unrelated eval alert",
              metric_type: "Groundedness",
              status: "healthy",
              no_of_alerts: 0,
              last_triggered: null,
              is_mute: false,
            },
          ],
          metadata: {
            total_rows: 120,
          },
        },
      },
    });

    render(<EvalAlertsTab evalName="Tone Check" />);

    expect(await screen.findByText("Tone drop alert")).toBeInTheDocument();
    expect(screen.queryByText("Unrelated eval alert")).not.toBeInTheDocument();
    expect(screen.getByText("Triggered")).toBeInTheDocument();
    expect(screen.getByTestId("eval-alerts-truncated")).toHaveTextContent(
      "first 2 of 120",
    );

    expect(mocks.get).toHaveBeenCalledWith(
      "/tracer/user-alerts/list_monitors/",
      expect.objectContaining({
        signal: expect.any(AbortSignal),
        params: {
          metric_type: "evaluation_metrics",
          page_number: 0,
          page_size: 100,
        },
      }),
    );

    fireEvent.click(screen.getByText("Tone drop alert"));
    expect(mocks.navigate).toHaveBeenCalledWith("/dashboard/alerts");
  });

  it("renders a single Create alert CTA in empty state and navigates to pre-filled flow", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { table: [], metadata: { total_rows: 0 } } },
    });

    render(<EvalAlertsTab evalName="Tone Check" />);

    await waitFor(() => {
      expect(screen.getByTestId("eval-alerts-empty")).toBeInTheDocument();
    });

    const buttons = screen.getAllByRole("button", { name: "Create alert" });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/alerts?create=1&metric_type=evaluation_metrics&metric=Tone+Check",
    );
  });

  it("disables Create alert buttons for Viewers and enables them for Members", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { table: [], metadata: { total_rows: 0 } } },
    });

    const { rerender } = render(
      <AuthContext.Provider value={{ role: "Viewer", authenticated: true }}>
        <EvalAlertsTab evalName="Tone Check" />
      </AuthContext.Provider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("eval-alerts-empty")).toBeInTheDocument();
    });
    const viewerBtn = screen.getByRole("button", { name: "Create alert" });
    expect(viewerBtn).toBeDisabled();
    fireEvent.click(viewerBtn);
    expect(mocks.navigate).not.toHaveBeenCalled();

    rerender(
      <AuthContext.Provider value={{ role: "Member", authenticated: true }}>
        <EvalAlertsTab evalName="Tone Check" />
      </AuthContext.Provider>,
    );
    const memberBtn = screen.getByRole("button", { name: "Create alert" });
    expect(memberBtn).toBeEnabled();
    fireEvent.click(memberBtn);
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/alerts?create=1&metric_type=evaluation_metrics&metric=Tone+Check",
    );
  });
});
