import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { DERIVING_LABEL } from "../build.constants";
import {
  buildFailureHeadline,
  formatBuildFailureDetail,
  jobToBuildProgress,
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
    expect(progress.failure.title).toBe("Validating scenarios");
    expect(progress.failure.detail).toBe(
      "Scenario checks timed out waiting for tool responses.",
    );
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

  it("prefers public_failure or diagnosis plain-words messages when raw message is a bare error class", () => {
    const detail = formatBuildFailureDetail(
      {
        message: "BundleAuthorError:",
        public_failure: {
          message: "The agent did not start cleanly during scenario generation.",
        },
      },
      "Generating scenarios",
    );
    expect(detail).toBe(
      "The agent did not start cleanly during scenario generation.",
    );
  });

  it("names the failed stage in BuildingPane instead of showing only the generic assembly error", () => {
    render(
      <BuildingPane
        done={["understand", "build"]}
        running={false}
        failure={{
          stepId: "generate-scenarios",
          title: "Generating scenarios",
          detail: "Stopped during generating scenarios. Retry the build or review your agent configuration.",
          retryable: true,
        }}
        primed={false}
      />,
    );

    expect(screen.getByTestId("deriving-label")).toHaveTextContent(
      "Build failed during generating scenarios",
    );
  });

  it("keeps canceled copy when the build was canceled and falls back when no stage is known", () => {
    expect(
      buildFailureHeadline({ stepId: null, canceled: false }, [], DERIVING_LABEL.failed),
    ).toBe(DERIVING_LABEL.failed);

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
