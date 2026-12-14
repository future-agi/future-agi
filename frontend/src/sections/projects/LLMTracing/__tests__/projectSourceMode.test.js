import { describe, expect, it } from "vitest";
import {
  isTraceListProjectReady,
  resolveTraceListSources,
} from "../projectSourceMode";

describe("isTraceListProjectReady", () => {
  it.each(["prototype", "observe", "demo", "future-direct-write"])(
    "enables exact lists for resolved non-simulator source %s",
    (projectSource) => {
      expect(
        isTraceListProjectReady({ projectId: "project-1", projectSource }),
      ).toBe(true);
    },
  );

  it.each([undefined, null, ""])(
    "waits for project source resolution before enabling (%s)",
    (projectSource) => {
      expect(
        isTraceListProjectReady({ projectId: "project-1", projectSource }),
      ).toBe(false);
    },
  );

  it("keeps simulator projects on the voice-call list", () => {
    expect(
      isTraceListProjectReady({
        projectId: "project-1",
        projectSource: "simulator",
      }),
    ).toBe(false);
  });

  it("allows the user detail view to make its intentional org-scoped read", () => {
    expect(
      isTraceListProjectReady({
        projectId: null,
        projectSource: "observe",
        allowOrgScope: true,
      }),
    ).toBe(true);
  });

  it("does not enable a project-scoped list before its id resolves", () => {
    expect(
      isTraceListProjectReady({
        projectId: null,
        projectSource: "observe",
      }),
    ).toBe(false);
  });
});

describe("resolveTraceListSources", () => {
  const loading = {
    isUserMode: false,
    projectDetail: undefined,
    isPlaceholderData: false,
    isSuccess: false,
    isError: false,
    rememberedSource: null,
  };

  it("confirms the source from this project's own detail", () => {
    expect(
      resolveTraceListSources({
        ...loading,
        projectDetail: { source: "observe" },
        isSuccess: true,
        rememberedSource: "simulator",
      }),
    ).toEqual({ confirmedSource: "observe", requestSource: "observe" });
  });

  it("never confirms from placeholder data", () => {
    expect(
      resolveTraceListSources({
        ...loading,
        projectDetail: { source: "observe" },
        isPlaceholderData: true,
        isSuccess: true,
      }),
    ).toEqual({ confirmedSource: undefined, requestSource: "observe" });
  });

  it("prefers the remembered source over placeholder data", () => {
    expect(
      resolveTraceListSources({
        ...loading,
        projectDetail: { source: "observe" },
        isPlaceholderData: true,
        isSuccess: true,
        rememberedSource: "simulator",
      }),
    ).toEqual({ confirmedSource: undefined, requestSource: "simulator" });
  });

  it("starts from the remembered source while detail loads", () => {
    expect(
      resolveTraceListSources({ ...loading, rememberedSource: "observe" }),
    ).toEqual({ confirmedSource: undefined, requestSource: "observe" });
  });

  it("drops the remembered source once detail fails", () => {
    const { confirmedSource, requestSource } = resolveTraceListSources({
      ...loading,
      isError: true,
      rememberedSource: "observe",
    });
    expect(confirmedSource).toBeUndefined();
    expect(
      isTraceListProjectReady({
        projectId: "project-1",
        projectSource: requestSource,
      }),
    ).toBe(false);
  });

  it("drops the remembered source when detail has no source", () => {
    const { confirmedSource, requestSource } = resolveTraceListSources({
      ...loading,
      projectDetail: {},
      isSuccess: true,
      rememberedSource: "observe",
    });
    expect(confirmedSource).toBeUndefined();
    expect(
      isTraceListProjectReady({
        projectId: "project-1",
        projectSource: requestSource,
      }),
    ).toBe(false);
  });

  it("always confirms user mode's org-scoped list", () => {
    expect(
      resolveTraceListSources({
        ...loading,
        isUserMode: true,
        rememberedSource: "simulator",
      }),
    ).toEqual({ confirmedSource: "observe", requestSource: "observe" });
  });

  it("requests nothing while loading with nothing remembered", () => {
    const { confirmedSource, requestSource } = resolveTraceListSources(loading);
    expect(confirmedSource).toBeUndefined();
    expect(
      isTraceListProjectReady({
        projectId: "project-1",
        projectSource: requestSource,
      }),
    ).toBe(false);
  });
});
