import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import BuildStoppedStrip from "../BuildStoppedStrip";

const { mockRetryMutate, mockAnswerMutate, mockInvalidate } = vi.hoisted(
  () => ({
    mockRetryMutate: vi.fn(),
    mockAnswerMutate: vi.fn(),
    mockInvalidate: vi.fn(),
  }),
);

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/api/simulate-environments/retryBuild", () => ({
  useRetryBuild: () => ({ mutate: mockRetryMutate, isPending: false }),
  invalidateBuildQueries: (...args) => mockInvalidate(...args),
}));

vi.mock("src/api/simulate-environments/versions", async (importOriginal) => ({
  ...(await importOriginal()),
  useAnswerNudge: () => ({ mutate: mockAnswerMutate, isPending: false }),
}));

vi.mock("../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
}));

const STEP = {
  no: 6,
  phase: "scenarios",
  stage: "validating_environment",
  label: "Validating environment",
};

const STATUS = { state: "failed", stage: "failed", retry_from: "validation" };

const offer = (reuse) => ({
  id: "nudge-1",
  state: "pending",
  triggerAgentVersion: { id: "v2", label: "v2" },
  facts: { firstBuild: true, reuse },
});

function renderStrip(newerOffer) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <BuildStoppedStrip
        envId="env-1"
        status={STATUS}
        step={STEP}
        newerOffer={newerOffer}
      />
    </QueryClientProvider>,
  );
}

describe("BuildStoppedStrip with a newer agent version", () => {
  beforeEach(() => {
    mockRetryMutate.mockReset();
    mockAnswerMutate.mockReset();
    mockInvalidate.mockReset();
  });

  it("keeps the plain retry when no newer version is offered", () => {
    renderStrip(null);

    expect(screen.queryByTestId("build-newer-version")).toBeNull();
    expect(
      screen.getByRole("button", { name: /resume from validation/i }),
    ).toBeEnabled();
  });

  it("offers Try again on the newer version in place of the plain retry", async () => {
    const user = userEvent.setup();
    mockAnswerMutate.mockImplementation((_variables, { onSuccess }) =>
      onSuccess({}),
    );
    renderStrip(
      offer({
        status: "keep",
        runsAgainFrom: "validation",
        stepsAgain: ["validation", "checks"],
        reason: "same_reading",
      }),
    );

    const area = screen.getByTestId("build-newer-version");
    expect(
      within(area).getByText("A newer agent version (v2) is available"),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /resume from validation/i }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: /start over from step 1/i }),
    ).toBeNull();

    await user.click(screen.getByRole("button", { name: "Try again on v2" }));

    expect(mockAnswerMutate).toHaveBeenCalledWith(
      { nudgeId: "nudge-1", answer: "yes" },
      expect.any(Object),
    );
    expect(mockInvalidate).toHaveBeenCalledWith(expect.anything(), "env-1");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("waits while the newer version is being checked", () => {
    renderStrip(
      offer({
        status: "checking",
        runsAgainFrom: null,
        stepsAgain: [],
        reason: "reading_version",
      }),
    );

    expect(screen.getByText("Checking v2")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Try again on v2" }),
    ).toBeDisabled();
  });

  it("asks before starting over and lists the steps that run again", async () => {
    const user = userEvent.setup();
    renderStrip(
      offer({
        status: "start_over",
        runsAgainFrom: "start",
        stepsAgain: [
          "reading",
          "design",
          "world",
          "scenarios",
          "validation",
          "checks",
        ],
        reason: "new_tool",
      }),
    );

    await user.click(screen.getByRole("button", { name: "Try again on v2" }));

    expect(mockAnswerMutate).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Try again on v2?")).toBeVisible();
    expect(
      within(dialog).getByText(
        /These steps run again: reading the agent, the design, the world, the scenarios, validation, the release checks\./,
      ),
    ).toBeVisible();

    await user.click(within(dialog).getByRole("button", { name: "Try again" }));

    expect(mockAnswerMutate).toHaveBeenCalledWith(
      { nudgeId: "nudge-1", answer: "yes" },
      expect.any(Object),
    );
  });
});
