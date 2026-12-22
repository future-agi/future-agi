import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import BatchJobsTab from "./BatchJobsTab";
import { normalizeGateway } from "../../context/GatewayContext";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../hooks/useBatchJobs", () => ({
  useSubmitBatch: () => ({ mutate: vi.fn(), isPending: false }),
  useBatchStatus: () => ({ data: undefined, isLoading: false }),
  useCancelBatch: () => ({ mutate: vi.fn(), isPending: false }),
}));

const INTRO =
  "A batch job runs a list of chat completion requests through the gateway in one submission, as your organization. Follow each job here and read or export its results.";
const OFF = "Batch submission from the console is not available yet.";

// Settings > Batch jobs says what a batch job is, keeps reported gateway
// batch settings visible, and, when console submission is unavailable, says
// so plainly while still letting an existing job be opened by ID.
describe("Batch jobs: what they are, and when submission is off", () => {
  it("says what a batch job is", () => {
    render(<BatchJobsTab config={{ batch: {} }} gatewayId="gateway-1" />);
    expect(screen.getByText(INTRO)).toBeInTheDocument();
    expect(screen.queryByText(OFF)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Submit batch job" }),
    ).toBeEnabled();
  });

  it("explains console submission is not available yet while keeping batch settings visible", async () => {
    const user = userEvent.setup();
    render(
      <BatchJobsTab
        config={{
          batch: {
            storage: "memory",
            default_max_concurrency: 10,
            max_body_bytes: 10485760,
          },
        }}
        gatewayId="gateway-1"
        submissionAvailable={false}
      />,
    );
    expect(screen.getByText(INTRO)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Submit batch job" }),
    ).toBeNull();
    expect(screen.getByText(OFF)).toBeInTheDocument();
    expect(screen.queryByText(/redis|cluster/i)).toBeNull();
    expect(
      screen.queryByText("This gateway did not report its batch settings."),
    ).toBeNull();
    expect(
      screen.getByText(
        "In this gateway node's memory: a restart loses its batches",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Set per submission (10 when a submission sets none)"),
    ).toBeInTheDocument();
    expect(screen.getByText("10 MiB")).toBeInTheDocument();
    expect(
      screen.getByText(
        "No batch jobs submitted in this view. Batch submission from the console is not available yet; you can still open a job by its ID.",
      ),
    ).toBeInTheDocument();
    await user.type(
      screen.getByRole("textbox", { name: "Batch job ID" }),
      "batch-earlier",
    );
    expect(screen.getByRole("button", { name: "Open job" })).toBeEnabled();
  });

  it("reads the gateway's delegated_batch_available; only false turns it off", () => {
    expect(
      normalizeGateway({ delegated_batch_available: false })
        .delegatedBatchAvailable,
    ).toBe(false);
    expect(
      normalizeGateway({ delegated_batch_available: true })
        .delegatedBatchAvailable,
    ).toBe(true);
    expect(normalizeGateway({}).delegatedBatchAvailable).toBeUndefined();
  });
});
