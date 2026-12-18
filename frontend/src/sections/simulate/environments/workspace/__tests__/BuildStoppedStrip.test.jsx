import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import BuildStoppedStrip from "../BuildStoppedStrip";

vi.mock("src/api/simulate-environments/retryBuild", () => ({
  useRetryBuild: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
}));

const STEP = {
  no: 1,
  phase: "agent",
  stage: "understanding_agent",
  label: "Understanding agent",
};

describe("BuildStoppedStrip attribution rendering", () => {
  it("renders outside_scope with no Retry button and a What we support link", () => {
    const publicFailure = {
      attribution: "outside_scope",
      code: "language_unsupported",
      title: "This agent isn't supported yet",
      message:
        "We can build Python and Node.js agents; this repo is Go. Changing the repo won't fix this today.",
      actions: ["contact_support"],
      incident_ref: null,
      charge_waived: false,
      retryable: false,
    };

    render(
      <BuildStoppedStrip
        envId="env-1"
        publicFailure={publicFailure}
        status={{
          stage: "failed",
          retry_from: "start",
          public_failure: publicFailure,
        }}
        step={STEP}
        onRetry={vi.fn()}
      />,
    );

    const strip = screen.getByTestId("build-stop-strip");
    expect(strip).toHaveAttribute("data-case", "outside_scope");
    expect(screen.getByText("This agent isn't supported yet")).toBeVisible();
    expect(screen.getByText(publicFailure.message)).toBeVisible();
    expect(screen.queryByRole("button", { name: /try again/i })).toBeNull();
    expect(screen.queryByTestId("incident-ref-chip")).toBeNull();
    const supportLink = screen.getByRole("link", { name: "What we support" });
    expect(supportLink).toHaveAttribute(
      "href",
      "https://docs.futureagi.com/docs/environments/reference/supported-agents",
    );
  });

  it("renders user_actionable with Retry only when actions includes retry, and Answer when actions includes answer", async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    const onAnswer = vi.fn();

    const retryableFailure = {
      attribution: "user_actionable",
      code: "lockfile_out_of_sync",
      title: "Your repo needs a change",
      message: "package-lock.json doesn't match package.json.",
      actions: ["edit_source", "retry"],
      incident_ref: null,
      charge_waived: false,
      retryable: true,
    };

    const { rerender } = render(
      <BuildStoppedStrip
        envId="env-1"
        publicFailure={retryableFailure}
        step={STEP}
        onRetry={onRetry}
      />,
    );

    expect(screen.getByTestId("build-stop-strip")).toHaveAttribute(
      "data-case",
      "user_actionable",
    );
    expect(screen.getByText("Your repo needs a change")).toBeVisible();
    expect(screen.getByText(retryableFailure.message)).toBeVisible();
    await user.click(screen.getByRole("button", { name: /try again/i }));
    expect(onRetry).toHaveBeenCalledTimes(1);

    const answerOnlyFailure = {
      ...retryableFailure,
      actions: ["answer"],
    };
    rerender(
      <BuildStoppedStrip
        envId="env-1"
        publicFailure={answerOnlyFailure}
        step={STEP}
        onRetry={onRetry}
        onAnswer={onAnswer}
      />,
    );

    expect(screen.queryByRole("button", { name: /try again/i })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Answer question" }));
    expect(onAnswer).toHaveBeenCalledTimes(1);
  });

  it("renders platform_internal with copyable HX incident_ref chip, Retry, and never exposes raw ALK internals", async () => {
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    const onRetry = vi.fn();
    const publicFailure = {
      attribution: "platform_internal",
      code: "internal_error",
      title: "Something went wrong on our side",
      message:
        "We've logged it as HX-7Q2M9KDA. This build won't count toward your usage. Retrying usually works.",
      actions: ["retry", "contact_support"],
      incident_ref: "HX-7Q2M9KDA",
      charge_waived: true,
      retryable: true,
    };

    render(
      <BuildStoppedStrip
        envId="env-1"
        publicFailure={publicFailure}
        status={{
          stage: "failed",
          retry_from: "start",
          public_failure: publicFailure,
          failure: {
            stage: "understanding_agent",
            code: "repair_exhausted",
            message:
              "Traceback: fi.alk.harness.process_runtime sk-secret-12345678901234567890",
          },
        }}
        step={STEP}
        onRetry={onRetry}
      />,
    );

    const strip = screen.getByTestId("build-stop-strip");
    expect(strip).toHaveAttribute("data-case", "platform_internal");
    expect(screen.getByText("Something went wrong on our side")).toBeVisible();
    expect(screen.getByTestId("incident-ref-chip")).toHaveTextContent(
      "HX-7Q2M9KDA",
    );

    await user.click(
      screen.getByRole("button", { name: /copy reference HX-7Q2M9KDA/i }),
    );
    expect(writeText).toHaveBeenCalledWith("HX-7Q2M9KDA");

    // Raw ALK internals must NEVER be rendered or offered in Show details.
    expect(screen.queryByRole("button", { name: "Show details" })).toBeNull();
    expect(strip).not.toHaveTextContent("Traceback");
    expect(strip).not.toHaveTextContent("fi.alk.harness");
    expect(strip).not.toHaveTextContent("sk-secret");

    await user.click(screen.getByRole("button", { name: /try again/i }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("never falls back to raw failure.message when public_failure is absent", () => {
    render(
      <BuildStoppedStrip
        envId="env-1"
        status={{
          stage: "failed",
          retry_from: "start",
          failure: {
            stage: "understanding_agent",
            code: "unknown_crash",
            message:
              "Traceback (most recent call last): /work/source/a.py sk-leak-12345678901234567890",
          },
        }}
        step={STEP}
        buildLog={null}
      />,
    );

    const strip = screen.getByTestId("build-stop-strip");
    expect(screen.queryByRole("button", { name: "Show details" })).toBeNull();
    expect(strip).not.toHaveTextContent("Traceback");
    expect(strip).not.toHaveTextContent("sk-leak");
    expect(strip).toHaveTextContent("Couldn't read the agent.");
  });

  it("keeps the Check the connection link on checks-stage user_actionable failures and hides it for platform_internal", () => {
    const { rerender } = render(
      <BuildStoppedStrip
        envId="env-1"
        agentId="agent-42"
        status={{
          stage: "failed",
          failure: { stage: "connecting_agent", domain: "agent" },
          public_failure: {
            attribution: "user_actionable",
            code: "agent_unreachable",
            title: "We couldn't reach your agent",
            message: "Check your agent credentials and endpoint.",
            actions: ["retry"],
          },
        }}
        step={{
          phase: "checks",
          stage: "connecting_agent",
          label: "Checking the agent",
        }}
        buildLog={null}
      />,
    );

    expect(
      screen.getByRole("link", { name: "Check the connection" }),
    ).toHaveAttribute("href", "/dashboard/agents/connected/agent-42");

    rerender(
      <BuildStoppedStrip
        envId="env-1"
        agentId="agent-42"
        status={{
          stage: "failed",
          failure: { stage: "connecting_agent", domain: "agent" },
          public_failure: {
            attribution: "platform_internal",
            code: "sandbox_timeout",
            title: "Something went wrong on our side",
            message: "Try again.",
            incident_ref: "HX-12345678",
            actions: ["retry"],
          },
        }}
        step={{
          phase: "checks",
          stage: "connecting_agent",
          label: "Checking the agent",
        }}
        buildLog={null}
      />,
    );

    expect(
      screen.queryByRole("link", { name: "Check the connection" }),
    ).toBeNull();
  });

  it("renders tool_not_bound with a Supported tool shapes docs link and per-tool message", () => {
    const publicFailure = {
      attribution: "user_actionable",
      code: "tool_not_bound",
      title: "Your repo needs a change",
      message:
        "The test world couldn't bind 1 of your agent's tools: verify_requester (built inside a function per conversation, not at module level at src/tools.ts:12). Export each Node/TypeScript tool at module level or serve it over HTTP.",
      actions: ["edit_source", "retry"],
      incident_ref: null,
      charge_waived: false,
      retryable: true,
    };

    render(
      <BuildStoppedStrip
        envId="env-1"
        publicFailure={publicFailure}
        status={{
          stage: "failed",
          retry_from: "start",
          public_failure: publicFailure,
        }}
        step={{
          no: 3,
          phase: "world",
          stage: "validating_environment",
          label: "Validating environment",
        }}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.getByText(publicFailure.message)).toBeVisible();
    expect(
      screen.getByRole("link", { name: "Supported tool shapes" }),
    ).toHaveAttribute(
      "href",
      "https://docs.futureagi.com/docs/environments/reference/supported-agents#tool-shapes",
    );
  });

  it("sends a Clone & rewire build with more than one service to a new build, not a resume", () => {
    const publicFailure = {
      attribution: "user_actionable",
      code: "entrypoint_ambiguous",
      title: "Your repo needs a change",
      message: "We found more than one way to start your agent: api, tools.",
      actions: ["edit_source", "retry"],
      fields: { options: ["api", "tools"] },
    };
    const strip = (providerImport) => (
      <BuildStoppedStrip
        envId="env-1"
        publicFailure={publicFailure}
        status={{
          stage: "failed",
          retry_from: "validation",
          public_failure: publicFailure,
        }}
        step={STEP}
        counts={{ scenarios: 2 }}
        providerImport={providerImport}
        newBuildHref="/dashboard/simulate/environments?build=vapi"
        onRetry={vi.fn()}
      />
    );
    const hint = /set to the one that serves your tools/;

    const { rerender } = render(strip(false));
    expect(screen.queryByText(hint)).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Resume from validation/ }),
    ).toBeVisible();

    rerender(strip(true));
    expect(screen.getByText(hint)).toHaveTextContent(
      "Start a new build with Public HTTP capability set to the one that serves your tools.",
    );
    expect(
      screen.queryByRole("button", { name: /Resume from validation/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Start over from step 1" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/resuming starts at validation/),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "New build" })).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments?build=vapi",
    );
  });

  it("never offers a build retry button for paused continuable designs", () => {
    const publicFailure = {
      attribution: "user_actionable",
      code: "design_waiting",
      title: "Waiting for your answer",
      message:
        "Nobody answered the design's question in time, so it paused. Continue it to answer and carry on.",
      actions: ["continue"],
      incident_ref: null,
      charge_waived: false,
      retryable: false,
    };

    const { rerender } = render(
      <BuildStoppedStrip
        envId="env-design"
        publicFailure={publicFailure}
        status={{
          stage: "failed",
          retry_from: "start",
          public_failure: publicFailure,
        }}
        step={STEP}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.getByText("Waiting for your answer")).toBeVisible();
    expect(screen.queryByRole("button", { name: /try again/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /start over/i })).toBeNull();

    // Even without public_failure (flag off), a continuable design must not offer build retry.
    rerender(
      <BuildStoppedStrip
        envId="env-design"
        status={{
          stage: "failed",
          retry_from: "start",
          failure: { code: "design_unfinished", message: "Design ran out of time." },
        }}
        step={STEP}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.queryByRole("button", { name: /try again/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /start over/i })).toBeNull();
  });
});
