import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import StepSyncSettings from "../AddIntegrationWizard/StepSyncSettings";

const mocks = vi.hoisted(() => ({ create: vi.fn() }));

vi.mock("src/api/integrations", () => ({
  useCreateConnection: () => ({
    mutate: mocks.create,
    isPending: false,
    error: null,
  }),
}));

const renderStep = (data) =>
  render(
    <StepSyncSettings
      data={{ syncIntervalSeconds: 300, ...data }}
      onUpdate={vi.fn()}
      onBack={vi.fn()}
      onSuccess={vi.fn()}
    />,
  );

const choices = () =>
  screen.getAllByRole("radio").map((radio) => radio.getAttribute("value"));

describe("StepSyncSettings", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("offers the whole history for an import", () => {
    renderStep({ platform: "langfuse" });
    expect(choices()).toEqual(["all", "from_date", "new_only"]);
    expect(screen.getByText("Import all traces")).toBeInTheDocument();
    expect(screen.getByText("All historical data")).toBeInTheDocument();
  });

  it.each([
    ["datadog", /last 18 hours/],
    ["posthog", /last 24 hours/],
    ["message_queue", /last 24 hours/],
  ])("says what the first %s export sends", (platform, sent) => {
    // "new_only" is what the wizard opens this step with.
    renderStep({
      platform,
      credentials: { api_key: "key" },
      backfillOption: "new_only",
    });
    expect(screen.getAllByRole("radio")[0]).toBeChecked();
    // The server has no "everything", no "only new" and no end for an export.
    expect(choices()).toEqual(["all", "from_date"]);
    expect(screen.getByText(sent)).toBeInTheDocument();
    expect(screen.queryByText(/All historical data/)).not.toBeInTheDocument();
    expect(screen.queryByText(/traces/i)).not.toBeInTheDocument();
  });

  it("creates a dated Datadog export with its start only", () => {
    renderStep({
      platform: "datadog",
      hostUrl: "https://api.datadoghq.com",
      credentials: { api_key: "key", site: "us1" },
      backfillOption: "from_date",
      backfillFromDate: "2026-12-23T20:00",
      backfillToDate: "2026-12-23T10:00",
    });
    expect(screen.queryByLabelText(/End Date/)).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Connect Integration" }),
    );

    expect(mocks.create).toHaveBeenCalledTimes(1);
    const [payload] = mocks.create.mock.calls[0];
    expect(payload).toMatchObject({
      platform: "datadog",
      credentials: { api_key: "key", site: "us1" },
      backfill_option: "from_date",
      backfill_from_date: new Date("2026-12-23T20:00").toISOString(),
    });
    expect(payload).not.toHaveProperty("backfill_to_date");
  });
});
