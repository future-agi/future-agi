import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { handleError } from "src/utils/queryErrorHandler";

vi.mock("../../sources/SourceReviewPanel", () => ({
  default: ({ reviewId, acceptLabel }) => (
    <div data-testid="source-review" data-review-id={reviewId}>
      {acceptLabel}
    </div>
  ),
}));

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
const useEnvironmentSourceReview = vi.fn(() => ({
  data: undefined,
  isError: false,
}));
vi.mock("src/api/simulate-environments/sourceImports", () => ({
  useEnvironmentSourceReview: (...args) => useEnvironmentSourceReview(...args),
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
  // The app's own mutation cache handler, which toasts what no page reports.
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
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
  useEnvironmentSourceReview.mockReset();
  useEnvironmentSourceReview.mockReturnValue({
    data: undefined,
    isError: false,
  });
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
});

describe("The copy's design", () => {
  it("shows the existing source review before starting the copy's builder", () => {
    const job = jobOf("queued", {
      source_review: { id: "review-1", state: "ready" },
    });
    job.status.stage = "awaiting_source_review";
    render(job);
    expect(screen.getByText("Review the sources")).toBeInTheDocument();
    expect(screen.getByTestId("source-review")).toHaveAttribute(
      "data-review-id",
      "review-1",
    );
    expect(
      screen.getByText("Approve sources and customize copy"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Builder chat")).toBeNull();
  });

  it.each([
    ["reading_sources", { state: "reading" }, "Reading sources"],
    [
      "applying_sources",
      { state: "reading", applying: true },
      "Applying changes",
    ],
    [
      "source_read_failed",
      { state: "needs_repair", failed: true },
      "Source failed",
    ],
    [
      "source_needs_repair",
      { state: "needs_repair", failed: false },
      "Needs review",
    ],
  ])(
    "shows %s status badge (never Awaiting approval) while copy sources are in %s",
    (stage, sourceReview, expectedLabel) => {
      const job = jobOf("queued", {
        source_review: { id: "review-1", ...sourceReview },
      });
      job.status.stage = stage;
      render(job);
      expect(screen.getByText("Review the sources")).toBeInTheDocument();
      expect(screen.getByText(expectedLabel)).toBeInTheDocument();
      expect(screen.queryByText("Awaiting approval")).toBeNull();
    },
  );

  it("shows Couldn't load sources (never Source failed) when fetching the copy's source review fails", () => {
    useEnvironmentSourceReview.mockReturnValue({
      data: undefined,
      isError: true,
    });
    const job = jobOf("queued", {
      source_review: { id: "review-1", state: "ready" },
    });
    job.status.stage = "awaiting_source_review";
    render(job);
    expect(screen.getByText("Couldn't load sources")).toBeInTheDocument();
    expect(screen.queryByText("Source failed")).toBeNull();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
  });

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
      result: "This copy is still stopping. Try again in a moment.",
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
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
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

describe("Validation progress and timeout recovery", () => {
  it("hides the previous validation status while a continued copy is queued", () => {
    const job = jobOf("queued");
    job.conversation = {
      events: [
        {
          kind: "authoring_activity",
          sequence: 1,
          payload: {
            event_type: "design_validation_progress",
            event: {
              phase: "postgres",
              completed: 30,
              total: 100,
              state: "failed",
            },
          },
        },
      ],
    };
    render(job);
    expect(screen.queryByText("Validation stopped")).not.toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("shows real counts without claiming the copy is ready", () => {
    const job = jobOf("provisioning");
    job.conversation = {
      events: [
        {
          kind: "authoring_activity",
          sequence: 4,
          payload: {
            event_type: "design_validation_progress",
            event: {
              phase: "postgres",
              completed: 36,
              total: 100,
              state: "running",
            },
          },
        },
      ],
    };
    render(job);
    expect(screen.getByText(/36 of 100 scenarios checked/)).toBeInTheDocument();
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "36",
    );
    expect(screen.queryByText(/Your copy is ready/)).not.toBeInTheDocument();
  });

  it("offers Continue only when the server confirms a recoverable checkpoint", async () => {
    render(
      jobOf(
        "failed",
        { customization_can_continue: true },
        { message: "Timed out" },
      ),
    );
    expect(
      screen.getByText(/Continue restores your last saved design/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await waitFor(() =>
      expect(continueHarnessCustomization).toHaveBeenCalledWith("copy-job"),
    );
  });

  it("does not offer Continue for a failed build without a checkpoint", () => {
    render(jobOf("failed", {}, { message: "Timed out" }));
    expect(
      screen.queryByRole("button", { name: "Continue" }),
    ).not.toBeInTheDocument();
  });
});

it("stops showing active validation when the turn fails before the job settles", () => {
  const job = jobOf("provisioning");
  job.conversation = {
    events: [
      {
        kind: "authoring_activity",
        sequence: 1,
        payload: {
          event_type: "design_validation_progress",
          event: {
            phase: "sqlite",
            completed: 20,
            total: 100,
            state: "running",
          },
        },
      },
      { kind: "turn_completed", sequence: 2, payload: { outcome: "failed" } },
    ],
  };
  render(job);
  expect(screen.getByText("Validation stopped")).toBeInTheDocument();
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
});
