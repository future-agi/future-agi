import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import ChooseProjectExperimentWinnerDrawer from "../ChooseProjectExperimentWinnerDrawer";

const mockPost = vi.fn();

vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useParams: () => ({ projectId: "project-123" }),
  };
});

vi.mock("src/utils/axios", () => ({
  default: {
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    project: {
      chooseWinner: () => "/tracer/project-version/project_version_winner/",
    },
  },
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: { pExperimentWinnerSettingsApplied: "winner_settings_applied" },
  PropertyName: { formFields: "form_fields" },
  trackEvent: vi.fn(),
}));

describe("ChooseProjectExperimentWinnerDrawer", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockPost.mockResolvedValue({ data: { status: true } });
  });

  it("seeds avg_latency_ms from avg_latency column value and omits stray avg_latency key", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const refreshGrid = vi.fn();

    render(
      <ChooseProjectExperimentWinnerDrawer
        open
        onClose={onClose}
        refreshGrid={refreshGrid}
        columns={[
          { id: "avg_cost", value: 3, groupBy: "System Metrics" },
          { id: "avg_latency", value: 1, groupBy: "System Metrics" },
        ]}
      />,
    );

    const latencyInput = document.querySelector('input[name="avg_latency_ms"]');
    const costInput = document.querySelector('input[name="avg_cost"]');
    expect(latencyInput).not.toBeNull();
    expect(costInput).not.toBeNull();
    expect(latencyInput.value).toBe("1");
    expect(costInput.value).toBe("3");

    await user.click(screen.getByRole("button", { name: /choose winner/i }));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledTimes(1);
    });

    const [url, payload] = mockPost.mock.calls[0];
    expect(url).toBe("/tracer/project-version/project_version_winner/");
    expect(payload.project_id).toBe("project-123");
    expect(payload.config.avg_latency_ms).toBe(1);
    expect(payload.config.avg_cost).toBe(3);
    expect(Object.prototype.hasOwnProperty.call(payload.config, "avg_latency")).toBe(
      false,
    );
  });

  it("defaults avg_latency_ms to 5 when no latency column is provided", async () => {
    const user = userEvent.setup();

    render(
      <ChooseProjectExperimentWinnerDrawer
        open
        onClose={vi.fn()}
        refreshGrid={vi.fn()}
        columns={[{ id: "avg_cost", value: 4, groupBy: "System Metrics" }]}
      />,
    );

    await user.click(screen.getByRole("button", { name: /choose winner/i }));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledTimes(1);
    });

    const [, payload] = mockPost.mock.calls[0];
    expect(payload.config.avg_latency_ms).toBe(5);
    expect(payload.config.avg_cost).toBe(4);
    expect(Object.prototype.hasOwnProperty.call(payload.config, "avg_latency")).toBe(
      false,
    );
  });
});
