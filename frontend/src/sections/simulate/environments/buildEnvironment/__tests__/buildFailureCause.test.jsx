import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { DERIVING_LABEL } from "../build.constants";
import {
  buildFailureHeadline,
  formatBuildFailureDetail,
  jobToBuildProgress,
  pipelineStatus,
} from "../buildPipeline.constants";
import BuildingPane from "../building/BuildingPane";

vi.mock("../building/DerivingAnimation", () => ({
  default: ({ label }) => <div data-testid="deriving-label">{label}</div>,
}));

describe("hosted environment build failure stage and cause naming", () => {
  it("anchors failures on the exact pipeline step instead of only the first step of the milestone", () => {
    const progress = jobToBuildProgress({
      status: {
        stage: "failed",
        failure: {
          stage: "validating_scenarios",
          message: "Scenario checks timed out waiting for tool responses.",
        },
      },
      events: [],
    });

    expect(progress.failure.stepId).toBe("validate-scenarios");
    expect(progress.failure.stageKnown).toBe(true);
    expect(progress.failure.title).toBe("Validating scenarios");
    expect(progress.failure.detail).toBe(
      "Scenario checks timed out waiting for tool responses.",
    );
  });

  it("marks earlier setup steps as done when a failure anchors mid-milestone", () => {
    const progress = jobToBuildProgress({
      status: {
        stage: "failed",
        failure: {
          stage: "building_environment",
          message: "Container image build failed.",
          retryable: true,
        },
      },
      events: [],
    });

    const timeline = pipelineStatus(["understand"], false, "setup", progress.failure);
    const byId = Object.fromEntries(timeline.map((s) => [s.id, s.status]));

    expect(byId.understand).toBe("done");
    expect(byId["generate-env"]).toBe("done");
    expect(byId["build-env"]).toBe("failed");
    expect(byId["validate-env"]).toBe("pending");
    expect(byId["generate-scenarios"]).toBe("pending");
  });

  it("replaces a bare error class with a plain-words reason and strips trailing bare error classes", () => {
    const bare = jobToBuildProgress({
      status: {
        stage: "failed",
        failure: {
          stage: "generating_scenarios",
          message: "BundleAuthorError:",
        },
      },
      events: [],
    });

    expect(bare.failure.stepId).toBe("generate-scenarios");
    expect(bare.failure.stageKnown).toBe(true);
    expect(bare.failure.detail).not.toMatch(/BundleAuthorError/);
    expect(bare.failure.detail).toContain("generating scenarios");

    const trailing = formatBuildFailureDetail(
      {
        message:
          "We could not run this agent version in its environment. BundleAuthorError:",
      },
      "Generating scenarios",
    );
    expect(trailing).toBe(
      "We could not run this agent version in its environment.",
    );
  });

  it("reads sibling status.public_failure.message when status.failure is null or a bare error class", () => {
    const customerView = jobToBuildProgress({
      status: {
        stage: "failed",
        failure: null,
        public_failure: {
          message: "The agent did not start cleanly during scenario generation.",
        },
      },
      events: [],
    });

    expect(customerView.failure.stageKnown).toBe(false);
    expect(customerView.failure.detail).toBe(
      "The agent did not start cleanly during scenario generation.",
    );
    expect(
      buildFailureHeadline(customerView.failure, [], DERIVING_LABEL.failed),
    ).toBe(DERIVING_LABEL.failed);

    const bareWithSibling = jobToBuildProgress({
      status: {
        stage: "failed",
        failure: {
          stage: "generating_scenarios",
          message: "BundleAuthorError:",
        },
        public_failure: {
          message: "The agent exited before scenario generation finished.",
        },
      },
      events: [],
    });

    expect(bareWithSibling.failure.stageKnown).toBe(true);
    expect(bareWithSibling.failure.detail).toBe(
      "The agent exited before scenario generation finished.",
    );
  });

  it("does not guess a stage in the headline or detail when status.failure is null or stage is unknown", () => {
    const noFailure = jobToBuildProgress({
      status: {
        stage: "failed",
        failure: null,
      },
      events: [],
    });

    expect(noFailure.failure.stageKnown).toBe(false);
    expect(
      buildFailureHeadline(noFailure.failure, [], DERIVING_LABEL.failed),
    ).toBe(DERIVING_LABEL.failed);
    expect(noFailure.failure.detail).not.toMatch(/understanding agent/i);

    const unknownStage = jobToBuildProgress({
      status: {
        stage: "failed",
        failure: {
          stage: "unmapped_backend_stage",
          message: "RuntimeError:",
          retryable: false,
        },
      },
      events: [],
    });

    expect(unknownStage.failure.stageKnown).toBe(false);
    expect(
      buildFailureHeadline(unknownStage.failure, [], DERIVING_LABEL.failed),
    ).toBe(DERIVING_LABEL.failed);
    expect(unknownStage.failure.detail).not.toMatch(/understanding agent/i);
    expect(unknownStage.failure.detail).not.toMatch(/Retry the build/i);
  });

  it("names the failed stage in BuildingPane when stageKnown is true and falls back when false", () => {
    const { rerender } = render(
      <BuildingPane
        done={["understand", "build"]}
        running={false}
        failure={{
          stepId: "generate-scenarios",
          stageKnown: true,
          title: "Generating scenarios",
          detail:
            "Stopped during generating scenarios. Retry the build or review your agent configuration.",
          retryable: true,
        }}
        primed={false}
      />,
    );

    expect(screen.getByTestId("deriving-label")).toHaveTextContent(
      "Build failed during generating scenarios",
    );

    rerender(
      <BuildingPane
        done={[]}
        running={false}
        failure={{
          stepId: "understand",
          stageKnown: false,
          title: "build",
          detail: "The build stopped before finishing. Review your agent configuration.",
          retryable: false,
        }}
        primed={false}
      />,
    );

    expect(screen.getByTestId("deriving-label")).toHaveTextContent(
      DERIVING_LABEL.failed,
    );
  });

  it("keeps canceled copy when the build was canceled", () => {
    render(
      <BuildingPane
        done={["understand"]}
        running={false}
        failure={{
          stepId: null,
          title: "canceled",
          detail: "You stopped this build.",
          retryable: false,
          canceled: true,
        }}
        primed={false}
      />,
    );

    expect(screen.getByTestId("deriving-label")).toHaveTextContent(
      DERIVING_LABEL.canceled,
    );
  });
});
