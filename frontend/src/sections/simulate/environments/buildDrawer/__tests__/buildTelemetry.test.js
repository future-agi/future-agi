import { beforeEach, describe, expect, it, vi } from "vitest";
import { Events } from "src/utils/Mixpanel/EventNames";

const mockTrackEvent = vi.hoisted(() => vi.fn());

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: mockTrackEvent,
}));

const {
  classifyBuildPath,
  classifyErrorReason,
  classifyPreflightReason,
  classifySourceKind,
  trackBuildDrawerOpened,
  trackBuildPathSelected,
  trackBuildPreflightCompleted,
  trackBuildSourcePrepared,
  trackBuildSubmitted,
} = await import("../buildTelemetry");

describe("buildTelemetry", () => {
  beforeEach(() => {
    mockTrackEvent.mockReset();
  });

  it("classifies build drawer paths into funnel categories", () => {
    expect(classifyBuildPath("scratch", "scratch")).toBe("scratch");
    expect(classifyBuildPath("github", "repo")).toBe("code");
    expect(classifyBuildPath("upload", "upload")).toBe("code");
    expect(classifyBuildPath("mcp-world", "mcpWorld")).toBe("mcp");
    expect(classifyBuildPath("saas-sandbox", "sandbox")).toBe("sandbox");
    expect(classifyBuildPath("container-image", "containerImage")).toBe(
      "container",
    );
    expect(classifyBuildPath("world:retail:start", "ready")).toBe(
      "ready_environment",
    );
    expect(classifyBuildPath("vapi", "hostedPlatform")).toBe("platform");
  });

  it("extracts safe source kinds without leaking URLs or repo names", () => {
    expect(
      classifySourceKind({ provider: "GitHub", repo: "acme/private-agent" }),
    ).toBe("github");
    expect(classifySourceKind({ uploadId: "upl-123" })).toBe("upload");
    expect(classifySourceKind({ repoUrl: "https://github.com/acme/x" })).toBe(
      "git",
    );
    expect(classifySourceKind({ endpoint: "https://agent.example.com" })).toBe(
      "endpoint",
    );
    expect(classifySourceKind(null)).toBe("unknown");
  });

  it("classifies preflight blocking reasons and error classes", () => {
    expect(
      classifyPreflightReason({
        ready_to_submit: false,
        checks: [{ id: "source.language", status: "block", reason_code: "language_unsupported" }],
      }),
    ).toBe("language_unsupported");
    expect(
      classifyPreflightReason({
        ready_to_submit: false,
        rejected: ["OPENAI_API_KEY"],
        checks: [],
      }),
    ).toBe("credentials_rejected");
    expect(
      classifyErrorReason({
        response: {
          status: 422,
          data: { detail: "Repository acme/secret was not found, or it is private" },
        },
      }),
    ).toEqual({ failureClass: "private_repo_or_not_found", httpStatus: 422 });
    expect(classifyErrorReason({ response: { status: 502 } })).toEqual({
      failureClass: "bad_gateway",
      httpStatus: 502,
    });
  });

  it("classifies the errors the app's axios rejects with", () => {
    expect(
      classifyErrorReason({ statusCode: 403, detail: "Not allowed." }),
    ).toEqual({ failureClass: "auth_error", httpStatus: 403 });
    expect(
      classifyErrorReason({
        statusCode: 422,
        detail: "Repository acme/secret was not found, or it is private",
      }),
    ).toEqual({ failureClass: "private_repo_or_not_found", httpStatus: 422 });
    expect(classifyErrorReason({ statusCode: 503 })).toEqual({
      failureClass: "bad_gateway",
      httpStatus: 503,
    });
    expect(classifyErrorReason({ transportCode: "ERR_NETWORK" })).toEqual({
      failureClass: "network_error",
      httpStatus: null,
    });
  });

  it("emits step-level funnel events with expected properties and no secrets", () => {
    trackBuildDrawerOpened({ way: "world:retail:start", resumed: true });
    expect(mockTrackEvent).toHaveBeenLastCalledWith(
      Events.simulateBuildDrawerOpened,
      {
        way: "world:start",
        path_category: "ready_environment",
        resumed: true,
      },
    );

    trackBuildPathSelected({ way: "github", panel: "repo", resumed: false });
    expect(mockTrackEvent).toHaveBeenLastCalledWith(
      Events.simulateBuildPathSelected,
      {
        way: "github",
        path_category: "code",
        panel: "repo",
        resumed: false,
      },
    );

    trackBuildSourcePrepared({
      status: "rejected",
      sourceKind: "github",
      reasonCode: "validation_error",
    });
    expect(mockTrackEvent).toHaveBeenLastCalledWith(
      Events.simulateBuildSourcePrepared,
      {
        status: "rejected",
        source_kind: "github",
        reason_code: "validation_error",
      },
    );

    trackBuildPreflightCompleted({
      data: {
        ready_to_submit: false,
        checks: [{ id: "source.subfolder", status: "block", reason_code: "source_unreachable" }],
      },
      canCommit: false,
      sourceKind: "github",
    });
    expect(mockTrackEvent).toHaveBeenLastCalledWith(
      Events.simulateBuildPreflightCompleted,
      {
        status: "blocked",
        source_kind: "github",
        ready_to_submit: false,
        can_commit: false,
        has_blocking_check: true,
        reason_code: "source_unreachable",
      },
    );

    trackBuildSubmitted({
      status: "submitted",
      envId: "job-42",
      sourceKind: "github",
      parallelism: 2,
    });
    expect(mockTrackEvent).toHaveBeenLastCalledWith(
      Events.simulateBuildSubmitted,
      {
        status: "submitted",
        source_kind: "github",
        env_id: "job-42",
        parallelism: 2,
      },
    );
  });
});
