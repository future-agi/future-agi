import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import AddIntegrationWizard from "../AddIntegrationWizard";

const created = vi.hoisted(() => ({ connection: null, payloads: [] }));

// The real StepSyncSettings runs; only the create request is replaced, and it
// answers with the API's actual envelope so the step's unwrapping and its
// hand-off to the wizard are both exercised.
vi.mock("src/api/integrations", () => ({
  useCreateConnection: () => ({
    mutate: (payload, { onSuccess }) => {
      created.payloads.push(payload);
      onSuccess({ data: { status: true, result: created.connection } });
    },
    isPending: false,
    error: null,
  }),
}));

vi.mock("../AddIntegrationWizard/StepPlatformSelect", () => ({
  default: () => null,
}));

vi.mock("../AddIntegrationWizard/StepProjectMapping", () => ({
  default: () => null,
}));

vi.mock("../AddIntegrationWizard/StepCredentials", () => ({
  default: ({ onNext }) => (
    <button type="button" onClick={onNext}>
      credentials-next
    </button>
  ),
}));

function finishWizard(connection) {
  created.connection = connection;
  created.payloads = [];
  render(
    <AddIntegrationWizard
      open
      onClose={vi.fn()}
      onSelectInstall={vi.fn()}
      initialPlatform="posthog"
    />,
  );
  fireEvent.click(screen.getByText("credentials-next"));
  fireEvent.click(screen.getByText("Connect Integration"));
}

describe("AddIntegrationWizard success step", () => {
  it("says the integration is active when it was created active", () => {
    finishWizard({ id: "conn-1", status: "active", status_message: "" });

    expect(created.payloads).toHaveLength(1);
    expect(created.payloads[0].platform).toBe("posthog");
    expect(screen.getByText(/now active/i)).toBeInTheDocument();
  });

  it("shows the status message instead when the initial sync could not start", () => {
    finishWizard({
      id: "conn-1",
      status: "error",
      status_message:
        "Could not start the initial sync. Use Sync Now to retry.",
    });

    expect(screen.queryByText(/now active/i)).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "Could not start the initial sync. Use Sync Now to retry.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("View Integration")).toBeInTheDocument();
  });
});
