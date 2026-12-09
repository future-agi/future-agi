import { createElement } from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import axios from "src/utils/axios";
import { LIVE_RUN_STATUS } from "../liveRun.constants";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
  createLiveViewHandlers,
} from "../__mocks__/liveView";
import {
  RUN_SHARE_ERROR_CODE,
  RUN_SHARE_EXPIRY_DAYS,
  createRunShare,
  fetchRunShare,
  fetchSharedRunReport,
  isRunShareable,
  resolveRunShareUrl,
  revokeRunShare,
  runShareKey,
  runSharePath,
  sharedRunReportPath,
  useCreateRunShare,
  useRevokeRunShare,
  useRunShare,
  useSharedRunReport,
} from "../runShare";

const server = setupServer();

function makeWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  function Wrapper({ children }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };

  return { queryClient, Wrapper };
}

describe("runShare API helpers and hooks", () => {
  // Preload the OpenAPI contract so the first axios request avoids dynamic-import latency.
  beforeAll(() => loadOpenApiContract());

  beforeAll(() => {
    server.listen({ onUnhandledRequest: "error" });
  });

  beforeEach(() => {
    server.use(...createLiveViewHandlers({ share: null }));
  });

  afterEach(() => {
    server.resetHandlers();
    delete axios.defaults.headers.common.Authorization;
    delete axios.defaults.headers.common["X-Organization-Id"];
    delete axios.defaults.headers.common["X-Workspace-Id"];
  });

  afterAll(() => {
    server.close();
  });

  it("builds contract-backed paths via apiPath()", () => {
    expect(runSharePath(LIVE_VIEW_IDS.testExecutionId)).toBe(
      `/simulate/v3/test-executions/${LIVE_VIEW_IDS.testExecutionId}/share/`,
    );
    expect(sharedRunReportPath(LIVE_VIEW_IDS.shareToken)).toBe(
      `/simulate/v3/shared-runs/${LIVE_VIEW_IDS.shareToken}/`,
    );
  });

  it("identifies terminal runs as shareable and active runs as non-shareable", () => {
    expect(isRunShareable(LIVE_RUN_STATUS.QUEUED)).toBe(false);
    expect(isRunShareable(LIVE_RUN_STATUS.RUNNING)).toBe(false);
    expect(isRunShareable(LIVE_RUN_STATUS.STOP_REQUESTED)).toBe(false);
    expect(isRunShareable(null)).toBe(false);

    expect(isRunShareable(LIVE_RUN_STATUS.COMPLETED)).toBe(true);
    expect(isRunShareable(LIVE_RUN_STATUS.FAILED)).toBe(true);
    expect(isRunShareable(LIVE_RUN_STATUS.STOPPED)).toBe(true);
    expect(isRunShareable(LIVE_RUN_STATUS.STOP_UNCONFIRMED)).toBe(true);
    expect(isRunShareable(LIVE_RUN_STATUS.CLEANUP_FAILED)).toBe(true);
    expect(isRunShareable(LIVE_RUN_STATUS.INTERRUPTED)).toBe(true);
  });

  it("resolves safe share URLs and rejects unsafe schemes", () => {
    expect(resolveRunShareUrl(LIVE_VIEW_FIXTURES.shareResponse)).toBe(
      LIVE_VIEW_FIXTURES.shareResponse.url,
    );
    expect(
      resolveRunShareUrl({
        token: "tok-1",
        url: "/shared/runs/tok-1",
      }),
    ).toBe(`${window.location.origin}/shared/runs/tok-1`);
    expect(
      resolveRunShareUrl({
        token: "tok-2",
        url: ["javascript", "alert(1)"].join(":"),
      }),
    ).toBe(`${window.location.origin}/shared/runs/tok-2`);
    expect(resolveRunShareUrl({ token: "tok-3" })).toBe(
      `${window.location.origin}/shared/runs/tok-3`,
    );
    expect(resolveRunShareUrl(null)).toBeNull();
  });

  it("returns null on 404 when no share link exists, and rethrows live_view_disabled", async () => {
    const empty = await fetchRunShare(LIVE_VIEW_IDS.testExecutionId);
    expect(empty).toBeNull();

    server.use(
      http.get("*/simulate/v3/test-executions/:testExecutionId/share/", () =>
        HttpResponse.json(
          {
            status: false,
            code: RUN_SHARE_ERROR_CODE.LIVE_VIEW_DISABLED,
            detail: "Live view disabled.",
          },
          { status: 404 },
        ),
      ),
    );

    await expect(
      fetchRunShare(LIVE_VIEW_IDS.testExecutionId),
    ).rejects.toMatchObject({
      statusCode: 404,
      code: RUN_SHARE_ERROR_CODE.LIVE_VIEW_DISABLED,
    });
  });

  it("creates, reads, fetches publicly without auth headers, and revokes a run share link (T18)", async () => {
    let seenCreateBody = null;
    let seenPublicHeaders = null;

    server.use(
      http.post(
        "*/simulate/v3/test-executions/:testExecutionId/share/",
        async ({ request }) => {
          seenCreateBody = await request.json();
          return HttpResponse.json(LIVE_VIEW_FIXTURES.shareResponse, {
            status: 201,
          });
        },
      ),
      http.get("*/simulate/v3/shared-runs/:token/", ({ request }) => {
        seenPublicHeaders = {
          authorization: request.headers.get("authorization"),
          organization: request.headers.get("x-organization-id"),
          workspace: request.headers.get("x-workspace-id"),
        };
        return HttpResponse.json(LIVE_VIEW_FIXTURES.sharedRunReport);
      }),
    );

    const created = await createRunShare(LIVE_VIEW_IDS.testExecutionId, {
      expiresInDays: RUN_SHARE_EXPIRY_DAYS.THIRTY_DAYS,
    });
    expect(seenCreateBody).toEqual({ expires_in_days: 30 });
    expect(created.token).toBe(LIVE_VIEW_IDS.shareToken);

    // Even if a stale browser session set default auth headers, the public report
    // request must go out unauthenticated.
    axios.defaults.headers.common.Authorization = "Bearer stale-token";
    axios.defaults.headers.common["X-Organization-Id"] = "org-1";
    axios.defaults.headers.common["X-Workspace-Id"] = "ws-1";

    const report = await fetchSharedRunReport(created.token);
    expect(report.environment_name).toBe("Customer Support Line");
    expect(seenPublicHeaders).toEqual({
      authorization: null,
      organization: null,
      workspace: null,
    });

    await expect(
      revokeRunShare(LIVE_VIEW_IDS.testExecutionId),
    ).resolves.toBeNull();
  });

  it("runs full React Query hook lifecycle: empty -> create -> public report -> revoke -> 404", async () => {
    let activeShare = null;
    server.use(
      http.get("*/simulate/v3/test-executions/:testExecutionId/share/", () => {
        if (!activeShare) {
          return HttpResponse.json(
            { status: false, code: "not_found", detail: "Not found." },
            { status: 404 },
          );
        }
        return HttpResponse.json(activeShare);
      }),
      http.post("*/simulate/v3/test-executions/:testExecutionId/share/", () => {
        activeShare = LIVE_VIEW_FIXTURES.shareResponse;
        return HttpResponse.json(activeShare, { status: 201 });
      }),
      http.delete(
        "*/simulate/v3/test-executions/:testExecutionId/share/",
        () => {
          activeShare = null;
          return new HttpResponse(null, { status: 204 });
        },
      ),
      http.get("*/simulate/v3/shared-runs/:token/", ({ params }) => {
        if (!activeShare || params.token !== activeShare.token) {
          return HttpResponse.json(
            { status: false, code: "not_found", detail: "Revoked." },
            { status: 404 },
          );
        }
        return HttpResponse.json(LIVE_VIEW_FIXTURES.sharedRunReport);
      }),
    );

    const { Wrapper } = makeWrapper();

    const shareHook = renderHook(
      () => useRunShare(LIVE_VIEW_IDS.testExecutionId),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(shareHook.result.current.isSuccess).toBe(true));
    expect(shareHook.result.current.share).toBeNull();

    const createHook = renderHook(
      () => useCreateRunShare(LIVE_VIEW_IDS.testExecutionId),
      { wrapper: Wrapper },
    );
    await act(async () => {
      await createHook.result.current.mutateAsync({
        expiresInDays: RUN_SHARE_EXPIRY_DAYS.SEVEN_DAYS,
      });
    });

    await waitFor(() =>
      expect(shareHook.result.current.share?.token).toBe(
        LIVE_VIEW_IDS.shareToken,
      ),
    );

    const publicHook = renderHook(
      () => useSharedRunReport(LIVE_VIEW_IDS.shareToken),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(publicHook.result.current.isSuccess).toBe(true));
    expect(publicHook.result.current.report?.ordinal).toBe(3);

    const revokeHook = renderHook(
      () => useRevokeRunShare(LIVE_VIEW_IDS.testExecutionId),
      { wrapper: Wrapper },
    );
    await act(async () => {
      await revokeHook.result.current.mutateAsync();
    });

    await waitFor(() => expect(shareHook.result.current.share).toBeNull());

    const revokedPublicHook = renderHook(
      () => useSharedRunReport(LIVE_VIEW_IDS.shareToken),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(revokedPublicHook.result.current.isError).toBe(true),
    );
    expect(revokedPublicHook.result.current.error?.statusCode).toBe(404);
  });

  it("ignores a stale GET started during an in-flight replacement even when AbortSignal is ignored", async () => {
    const oldShare = {
      ...LIVE_VIEW_FIXTURES.shareResponse,
      token: "shr_stale_mid",
      url: "https://app.futureagi.com/shared/runs/shr_stale_mid",
    };
    const newShare = {
      ...LIVE_VIEW_FIXTURES.shareResponse,
      token: "shr_fresh_mid",
      url: "https://app.futureagi.com/shared/runs/shr_fresh_mid",
    };

    let releaseMidGet;
    let releasePost;
    let getCalls = 0;

    // Spy on axios directly so the deferred GET ignores AbortSignal completely,
    // exercising the per-execution mutation epoch guard.
    const getSpy = vi.spyOn(axios, "get").mockImplementation(() => {
      getCalls += 1;
      if (getCalls === 1) {
        return Promise.resolve({ data: oldShare });
      }
      return new Promise((resolve) => {
        releaseMidGet = () => resolve({ data: oldShare });
      });
    });
    const postSpy = vi.spyOn(axios, "post").mockImplementation(
      () =>
        new Promise((resolve) => {
          releasePost = () => resolve({ data: newShare });
        }),
    );

    try {
      const { queryClient, Wrapper } = makeWrapper();
      const shareHook = renderHook(
        () => useRunShare(LIVE_VIEW_IDS.testExecutionId),
        { wrapper: Wrapper },
      );
      await waitFor(() =>
        expect(shareHook.result.current.share?.token).toBe("shr_stale_mid"),
      );

      const createHook = renderHook(
        () => useCreateRunShare(LIVE_VIEW_IDS.testExecutionId),
        { wrapper: Wrapper },
      );

      let postPromise;
      await act(async () => {
        postPromise = createHook.result.current.mutateAsync({
          expiresInDays: RUN_SHARE_EXPIRY_DAYS.THIRTY_DAYS,
        });
      });

      // Trigger a GET *during* the in-flight POST.
      const midGetPromise = queryClient.refetchQueries({
        queryKey: runShareKey(LIVE_VIEW_IDS.testExecutionId),
      });
      await waitFor(() => expect(releaseMidGet).toBeTypeOf("function"));

      // Commit the POST first, then resolve the stale mid-mutation GET.
      await act(async () => {
        releasePost();
        await postPromise;
      });
      await waitFor(() =>
        expect(shareHook.result.current.share?.token).toBe("shr_fresh_mid"),
      );

      await act(async () => {
        releaseMidGet();
        await midGetPromise;
      });

      expect(shareHook.result.current.share?.token).toBe("shr_fresh_mid");
      expect(shareHook.result.current.share?.url).toBe(newShare.url);
    } finally {
      getSpy.mockRestore();
      postSpy.mockRestore();
    }
  });

  it("serializes overlapping Replace POST and Revoke DELETE so a delayed POST cannot commit after DELETE", async () => {
    const newShare = {
      ...LIVE_VIEW_FIXTURES.shareResponse,
      token: "shr_serialized_1",
      url: "https://app.futureagi.com/shared/runs/shr_serialized_1",
    };
    const events = [];
    let releasePost = null;

    const postSpy = vi.spyOn(axios, "post").mockImplementation(
      () =>
        new Promise((resolve) => {
          events.push("post:start");
          releasePost = () => {
            events.push("post:end");
            resolve({ data: newShare });
          };
        }),
    );
    const deleteSpy = vi.spyOn(axios, "delete").mockImplementation(async () => {
      events.push("delete:start");
      events.push("delete:end");
      return { data: null };
    });

    try {
      const { Wrapper } = makeWrapper();
      const shareHook = renderHook(
        () => useRunShare(LIVE_VIEW_IDS.testExecutionId),
        { wrapper: Wrapper },
      );
      await waitFor(() =>
        expect(shareHook.result.current.isSuccess).toBe(true),
      );

      const createHook = renderHook(
        () => useCreateRunShare(LIVE_VIEW_IDS.testExecutionId),
        { wrapper: Wrapper },
      );
      const revokeHook = renderHook(
        () => useRevokeRunShare(LIVE_VIEW_IDS.testExecutionId),
        { wrapper: Wrapper },
      );

      let postPromise;
      let deletePromise;
      await act(async () => {
        postPromise = createHook.result.current.mutateAsync({
          expiresInDays: RUN_SHARE_EXPIRY_DAYS.THIRTY_DAYS,
        });
        deletePromise = revokeHook.result.current.mutateAsync();
      });

      await waitFor(() => expect(releasePost).toBeTypeOf("function"));
      // DELETE must wait until POST finishes — never overtaken on the wire.
      expect(events).toEqual(["post:start"]);

      await act(async () => {
        releasePost();
        await Promise.all([postPromise, deletePromise]);
      });

      expect(events).toEqual([
        "post:start",
        "post:end",
        "delete:start",
        "delete:end",
      ]);
      expect(shareHook.result.current.share).toBeNull();
    } finally {
      postSpy.mockRestore();
      deleteSpy.mockRestore();
    }
  });
});
