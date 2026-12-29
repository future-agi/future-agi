import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import EvalAlertsTab, { buildEvalAlertCreateUrl } from "../EvalAlertsTab";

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

const EVAL_ID = "11111111-1111-4111-8111-111111111111";
const CREATE_URL = `/dashboard/alerts?create=1&metric_type=evaluation_metrics&metric=${EVAL_ID}`;

describe("EvalAlertsTab helpers", () => {
  it("builds alert creation URL pre-filled with evaluation_metrics and the template id", () => {
    expect(buildEvalAlertCreateUrl(EVAL_ID)).toBe(CREATE_URL);
  });

  it("leaves metric out when there is no id", () => {
    expect(buildEvalAlertCreateUrl("")).toBe(
      "/dashboard/alerts?create=1&metric_type=evaluation_metrics",
    );
  });
});

describe("EvalAlertsTab component", () => {
  beforeEach(() => {
    mocks.navigate.mockReset();
    mocks.get.mockReset();
  });

  it("asks for this template's monitors, renders them as returned, and shows truncation notice when capped", async () => {
    mocks.get.mockResolvedValue({
      data: {
        result: {
          table: [
            {
              id: "m-1",
              name: "Toxicity spike alert",
              metric_type: "toxicity_23_Dec_2026",
              status: "triggered",
              no_of_alerts: 3,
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

    render(<EvalAlertsTab evalId={EVAL_ID} evalName="toxicity" />);

    expect(await screen.findByText("Toxicity spike alert")).toBeInTheDocument();
    expect(screen.queryByTestId("eval-alerts-empty")).not.toBeInTheDocument();
    expect(screen.getByText(/toxicity_23_Dec_2026/)).toBeInTheDocument();
    expect(screen.getByText("Triggered")).toBeInTheDocument();
    expect(screen.getByTestId("eval-alerts-truncated")).toHaveTextContent(
      "first 1 of 120",
    );

    expect(mocks.get).toHaveBeenCalledWith(
      "/tracer/user-alerts/list_monitors/",
      expect.objectContaining({
        signal: expect.any(AbortSignal),
        params: {
          metric_type: "evaluation_metrics",
          eval_template_id: EVAL_ID,
          page_number: 0,
          page_size: 100,
        },
      }),
    );

    fireEvent.click(screen.getByText("Toxicity spike alert"));
    expect(mocks.navigate).toHaveBeenCalledWith("/dashboard/alerts");
  });

  it("renders a single Create alert CTA in empty state and navigates to pre-filled flow", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { table: [], metadata: { total_rows: 0 } } },
    });

    render(<EvalAlertsTab evalId={EVAL_ID} evalName="toxicity" />);

    await waitFor(() => {
      expect(screen.getByTestId("eval-alerts-empty")).toBeInTheDocument();
    });
    expect(mocks.get).toHaveBeenCalledWith(
      "/tracer/user-alerts/list_monitors/",
      expect.objectContaining({
        params: expect.objectContaining({ eval_template_id: EVAL_ID }),
      }),
    );

    const buttons = screen.getAllByRole("button", { name: "Create alert" });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(mocks.navigate).toHaveBeenCalledWith(CREATE_URL);
  });

  it("disables Create alert buttons for Viewers and enables them for Members", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { table: [], metadata: { total_rows: 0 } } },
    });

    const { rerender } = render(
      <AuthContext.Provider value={{ role: "Viewer", authenticated: true }}>
        <EvalAlertsTab evalId={EVAL_ID} evalName="toxicity" />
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
        <EvalAlertsTab evalId={EVAL_ID} evalName="toxicity" />
      </AuthContext.Provider>,
    );
    const memberBtn = screen.getByRole("button", { name: "Create alert" });
    expect(memberBtn).toBeEnabled();
    fireEvent.click(memberBtn);
    expect(mocks.navigate).toHaveBeenCalledWith(CREATE_URL);
  });
});
