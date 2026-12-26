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
const OFF =
  "Batch jobs can't be submitted from the console yet. You can open an existing job by its ID, and an Owner or Admin can cancel it.";

// Settings > Batch jobs says what a batch job is, and, while the console
// cannot submit one (the server says so for every deployment), says that up
// front without blaming the deployment: an existing job can still be opened.
describe("Batch jobs: what they are, and when submission is off", () => {
  it("says what a batch job is", () => {
    render(<BatchJobsTab config={{ batch: {} }} gatewayId="gateway-1" />);
    expect(screen.getByText(INTRO)).toBeInTheDocument();
    expect(screen.queryByText(OFF)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Submit batch job" }),
    ).toBeEnabled();
  });

  it("says why submission is off when it is off", async () => {
    const user = userEvent.setup();
    render(
      <BatchJobsTab
        config={{ batch: {} }}
        gatewayId="gateway-1"
        submissionAvailable={false}
      />,
    );
    expect(screen.getByText(INTRO)).toBeInTheDocument();
    // Nothing can be submitted, so neither the header nor the empty tile
    // offers a Submit button; the notice says why.
    expect(
      screen.queryByRole("button", { name: "Submit batch job" }),
    ).toBeNull();
    expect(screen.getByText(OFF)).toBeInTheDocument();
    expect(
      screen.getByText(
        "No batch jobs in this view. Open an existing job by its ID.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/deployment|cluster|Redis/)).toBeNull();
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
