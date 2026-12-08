import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
} from "src/utils/test-utils";

const navigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

vi.mock("notistack", async () => {
  const actual = await vi.importActual("notistack");
  return { ...actual, enqueueSnackbar: vi.fn() };
});
vi.mock("src/api/harness/harness", () => ({ cancelHarnessJob: vi.fn() }));
vi.mock("src/api/harness/releases", () => ({
  continueHarnessCustomization: vi.fn(),
}));

// The chat is the builder's own console; this page only places it.
vi.mock("../../../buildEnvironment/console/BuilderConsole", () => ({
  default: () => <div>Builder chat</div>,
}));

const { enqueueSnackbar } = await import("notistack");
const { cancelHarnessJob } = await import("src/api/harness/harness");
const { continueHarnessCustomization } = await import(
  "src/api/harness/releases"
);
const { default: useSimulationAccess } = await import(
  "../../../hooks/useSimulationAccess"
);
const { default: CustomizeTheCopy } = await import("../CustomizeTheCopy");

const CHAT = { turns: [], running: false, send: vi.fn() };
const jobOf = (state, extra = {}, failure = null) => ({
  // The job read's shape: details under job, state and failure under status.
  status: { state, failure },
  job: {
    metadata: {
      customization: {
        source: { environment_name: "retail", suite_id: "suite-1" },
        change: "Refunds over $500 need a supervisor",
      },
      ...extra,
    },
  },
});

const render = (job, chat = CHAT) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  baseRender(
    <QueryClientProvider client={client}>
      <CustomizeTheCopy jobId="copy-job" job={job} chat={chat} />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  navigate.mockReset();
  enqueueSnackbar.mockReset();
  cancelHarnessJob.mockReset();
  cancelHarnessJob.mockResolvedValue({});
  continueHarnessCustomization.mockReset();
  continueHarnessCustomization.mockResolvedValue({});
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
});

describe("The copy's design", () => {
  it("shows the change and where the copy comes from, beside the builder", () => {
    render(jobOf("running"));

    expect(screen.getByText("Retail · copy")).toBeInTheDocument();
    expect(
      screen.getByText("Refunds over $500 need a supervisor"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The ready world and your change"),
    ).toBeInTheDocument();
    expect(screen.getByText("Builder chat")).toBeInTheDocument();
    // The copy is the organization's release: no narrower privacy is promised.
    expect(
      screen.getByText(/Private to your organization/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/this workspace/)).not.toBeInTheDocument();
  });

  it("says what the builder is doing while the job is still provisioning", () => {
    render(jobOf("provisioning"), { ...CHAT, waiting: true });
    expect(screen.getByText("Needs input")).toBeInTheDocument();
  });

  it("shows the job's own ending once it has one", () => {
    render(jobOf("failed"), { ...CHAT, waiting: true });
    expect(screen.queryByText("Needs input")).toBeNull();
  });

  it("stops saying nothing is saved once the design is approved in the chat", () => {
    const question = {
      kind: "question",
      message_id: "q-1",
      payload: {
        design_proposal: { dependencies: [] },
        options: [{ id: "approve", label: "Build this" }],
      },
    };
    render({
      ...jobOf("provisioning"),
      conversation: {
        messages: [
          question,
          { role: "user", reply_to: "q-1", content: "Build this" },
        ],
      },
    });
    expect(screen.queryByText(/Nothing is saved until you approve/)).toBeNull();
    expect(
      screen.getByText(/Approved\. The copy is building/),
    ).toBeInTheDocument();
  });

  it("opens the finished copy to use with an agent", () => {
    render(
      jobOf("completed", {
        customization_result: {
          environment_release_id: "rel-copy",
          scenario_count: 12,
        },
      }),
    );

    expect(screen.getByText(/Your copy is ready/)).toBeInTheDocument();
    // A finished copy has nothing left to stop.
    expect(
      screen.queryByRole("button", { name: "Cancel build" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Use with my agent" }));

    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments?build=world%3Arel-copy%3Astart",
    );
  });

  it("says why a copy wasn't made", () => {
    render(
      jobOf(
        "failed",
        {},
        { code: "design_stopped", message: "no such records" },
      ),
    );

    expect(screen.getByText("no such records")).toBeInTheDocument();
  });

  it("stops the build only once it's confirmed, sending no free-text reason", async () => {
    render(jobOf("running"));

    fireEvent.click(screen.getByRole("button", { name: "Cancel build" }));
    expect(cancelHarnessJob).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Stop building" }));

    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(cancelHarnessJob.mock.calls[0]).toEqual(["copy-job"]);
  });

  it("continues a copy that paused on a question", async () => {
    render(jobOf("parked"));

    expect(screen.getByText("Paused")).toBeInTheDocument();
    expect(screen.getByText(/paused on a question/)).toBeInTheDocument();
    // Paused, not ended: it can still be stopped.
    expect(
      screen.getByRole("button", { name: "Cancel build" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() =>
      expect(continueHarnessCustomization).toHaveBeenCalledWith("copy-job"),
    );
  });

  it("says why a paused copy can't continue yet", async () => {
    // The axios client rejects with the API's error body.
    continueHarnessCustomization.mockRejectedValue({
      error: "customization_still_stopping",
      message: "This copy is still stopping. Try again in a moment.",
      statusCode: 409,
    });
    render(jobOf("parked"));

    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "This copy is still stopping. Try again in a moment.",
        { variant: "error" },
      ),
    );
  });

  it("a viewer can't continue a paused copy", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    render(jobOf("parked"));

    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();
  });
});
