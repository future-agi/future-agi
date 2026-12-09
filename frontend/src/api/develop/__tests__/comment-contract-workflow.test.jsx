// Exercise the claimed surface with real builders, hooks and grid view state.
// Only HTTP transport is replaced; the composed generated contracts are real.
import React, { useEffect, useMemo, useState } from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import client, { endpoints } from "src/utils/axios";
import {
  getContractedApiMethods,
  uncontractedApiPath,
} from "src/api/contracts/api-surface";
import { setCollabOfferForTest } from "src/sections/common/Collab/collabOffer";
import CollabFooterLinks from "src/sections/common/Collab/CollabFooterLinks";
import {
  getDataGridFilters,
  useDataGridView,
  useDataGridViewStore,
} from "src/sections/develop-detail/DataTab/DataGrid/useDataGridView";
import {
  collabKeys,
  fetchDatasetComments,
  useDatasetComments,
  useDeleteComment,
  usePatchComment,
  usePostComment,
  useRowComments,
} from "../row-collab";
import { rowViewKeys } from "../row-view";
import { getDataSource } from "src/sections/develop-detail/DataTab/DevelopDataV2";
import {
  useDevelopFilterStore,
  useDevelopSearchStore,
} from "src/sections/develop-detail/states";
import { useAsOfViewStore } from "src/sections/develop-detail/DataTab/Versions/versionedSource";

vi.mock("src/utils/Mixpanel", async () => ({
  ...(await import("src/utils/Mixpanel/EventNames")),
  PropertyName: { status: "status" },
  resetUser: vi.fn(),
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn() },
}));
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "https://offline.invalid",
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: vi.fn(),
  clearTokens: vi.fn(),
  getIsRefreshing: vi.fn(),
  getRefreshToken: vi.fn(),
  getRememberMe: vi.fn(),
  processQueue: vi.fn(),
  refreshTokenRequest: vi.fn(),
  setIsRefreshing: vi.fn(),
  setSession: vi.fn(),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/sections/common/Collab/AssignDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: vi.fn(),
}));

const DATASET = "00000000-0000-4000-8000-000000000001";
const ROW = "00000000-0000-4000-8000-000000000002";
const OTHER_ROW = "00000000-0000-4000-8000-000000000003";
const ME = { id: "00000000-0000-4000-8000-000000000004", name: "Reviewer" };
const RUN = "00000000-0000-4000-8000-000000000005";
const AT = "2026-01-02T03:04:05Z";
const SUMMARY = `/model-hub/datasets/${DATASET}/comments/`;
const rowUrl = (id) => `/model-hub/datasets/${DATASET}/rows/${id}/comments/`;
const detailUrl = (comment) => `${rowUrl(comment.row_id)}${comment.id}/`;
const TABLE = `/model-hub/develops/${DATASET}/get-dataset-table/`;
const templates = [
  ["/model-hub/datasets/{dataset_id}/comments/", ["get"]],
  ["/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/", ["get", "post"]],
  [
    "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/",
    ["delete", "patch"],
  ],
];
const limits = {
  body_max: 2000,
  warn_from: 1800,
  reactions: ["👍", "✅", "👀"],
  excerpt: 140,
};
const originalAdapter = client.defaults.adapter;
let queryClient;
let adapter;
let comments;
let gridApi;

const live = () => comments.filter((comment) => !comment.deleted);
const open = () =>
  live().filter((comment) => !comment.parent_id && !comment.resolved);
const mentioned = () => live().filter((comment) => comment.mentions.length > 0);
const rowIds = (items) => [...new Set(items.map((comment) => comment.row_id))];
const summary = () => ({
  rows: rowIds(open()).map((rowId, index) => ({
    row_id: rowId,
    n: index + 1,
    open: open().filter((comment) => comment.row_id === rowId).length,
    resolved: 0,
    total: open().filter((comment) => comment.row_id === rowId).length,
    latest_at: AT,
  })),
  row_ids: rowIds(open()),
  total_open: open().length,
  open_rows: rowIds(open()).length,
  mentions_of_me: mentioned().length,
  mention_row_ids: rowIds(mentioned()),
});
const mentionsOf = (body) =>
  body.includes(`(user:${ME.id})`) ? [{ ...ME, can_view: true }] : [];

function transport(config) {
  const body = config.data ? JSON.parse(config.data) : {};
  let result;
  let status = 200;
  if (config.url === SUMMARY) {
    result = summary();
  } else if (config.url === TABLE) {
    const [filter] = JSON.parse(config.params.filters);
    const value = filter?.filter_config.filter_value[0];
    const ids = value
      ? rowIds(value === "open" ? open() : mentioned())
      : [ROW, OTHER_ROW];
    result = {
      table: ids.map((id) => ({ row_id: id })),
      metadata: { total_rows: ids.length },
    };
  } else if (config.method === "post") {
    const parent = comments.find((comment) => comment.id === body.parent_id);
    const suffix = String(comments.length + 10).padStart(12, "0");
    result = {
      id: `00000000-0000-4000-8000-${suffix}`,
      dataset_id: DATASET,
      row_id: config.url === rowUrl(ROW) ? ROW : OTHER_ROW,
      run_id: parent?.run_id ?? body.run_id ?? null,
      parent_id: parent?.id ?? null,
      anchor: parent?.anchor ?? body.anchor ?? { kind: "row" },
      author: ME,
      body: body.body,
      mentions: mentionsOf(body.body),
      reactions: {},
      resolved: false,
      resolved_by: null,
      resolved_at: null,
      created_at: AT,
      edited_at: null,
      deleted: false,
    };
    comments.push(result);
    status = 201;
  } else if (config.method === "patch" || config.method === "delete") {
    const comment = comments.find((item) => detailUrl(item) === config.url);
    if (!comment) throw new Error(`Unexpected comment request: ${config.url}`);
    if (config.method === "delete") {
      comment.deleted = true;
      result = { deleted: true };
    } else {
      if (body.body !== undefined) {
        Object.assign(comment, {
          body: body.body,
          mentions: mentionsOf(body.body),
          edited_at: AT,
        });
      }
      if (body.resolved !== undefined) {
        Object.assign(comment, {
          resolved: body.resolved,
          resolved_by: body.resolved ? ME : null,
          resolved_at: body.resolved ? AT : null,
        });
      }
      if (body.react) {
        if (comment.reactions[body.react]) delete comment.reactions[body.react];
        else comment.reactions[body.react] = [ME.id];
      }
      result = comment;
    }
  } else if (config.method === "get" && config.url === rowUrl(ROW)) {
    const roots = live().filter(
      (comment) =>
        comment.row_id === ROW &&
        !comment.parent_id &&
        (config.params.run_id === "all" ||
          comment.run_id === (config.params.run_id ?? null)),
    );
    result = {
      threads: roots.map((root) => ({
        root,
        replies: live().filter((comment) => comment.parent_id === root.id),
        can_resolve: true,
        mention_ids: root.mentions.map((person) => person.id),
        run_label: root.run_id ? "#1" : null,
      })),
      open: roots.filter((root) => !root.resolved).length,
      limits,
      access: { [ME.id]: true },
      me: { ...ME, is_admin: true, perms: { view: true, edit: true } },
      run_id: config.params.run_id ?? null,
      run_label: config.params.run_id === RUN ? "#1" : null,
    };
  } else {
    throw new Error(`Unexpected request: ${config.method} ${config.url}`);
  }
  return Promise.resolve({
    status,
    statusText: "OK",
    headers: {},
    config,
    data: { status: true, result: JSON.parse(JSON.stringify(result)) },
  });
}

/* eslint-disable react/prop-types */
function Wrapper({ children }) {
  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}
/* eslint-enable react/prop-types */

function FooterGrid() {
  const gridView = useDataGridView(DATASET);
  const filterKey = JSON.stringify(getDataGridFilters(DATASET));
  const [grid, setGrid] = useState({ rowData: [], rowCount: 0 });
  // Use the actual AG Grid datasource, including its unconditional cache hit
  // for a previously loaded, non-invalidated production dataset-detail key.
  const { source, params } = useMemo(() => {
    const gridSource = getDataSource(
      queryClient,
      DATASET,
      vi.fn(),
      vi.fn(),
      vi.fn(),
      { current: null },
      true,
    );
    const gridParams = {
      request: { startRow: 0, sortModel: [] },
      success: setGrid,
      fail: () => {
        throw new Error("Grid read failed");
      },
      api: {
        setGridOption: vi.fn(),
        refreshServerSide: vi.fn(() => gridSource.getRows(gridParams)),
      },
    };
    gridApi = gridParams.api;
    return { source: gridSource, params: gridParams };
  }, []);
  useEffect(() => {
    source.getRows(params);
  }, [source, params, filterKey]);
  useEffect(() => () => source.destroy(), [source]);
  return (
    <>
      <CollabFooterLinks datasetId={DATASET} gridView={gridView} />
      <output data-testid="grid-rows">
        {JSON.stringify(grid.rowData.map((row) => row.row_id))}
      </output>
      <output data-testid="grid-count">{grid.rowCount}</output>
    </>
  );
}

beforeEach(() => {
  comments = [];
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  adapter = vi.fn(transport);
  client.defaults.adapter = adapter;
  setCollabOfferForTest({ all: false, madeReal: ["dataset.collab.comments"] });
  useDataGridViewStore.setState({ views: {} });
  useAsOfViewStore.setState({ views: {} });
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSearchStore.getState().setSearch("");
  window.history.replaceState({}, "", "/");
});

afterEach(() => {
  cleanup();
  client.defaults.adapter = originalAdapter;
  setCollabOfferForTest(null);
  useDataGridViewStore.setState({ views: {} });
  useAsOfViewStore.setState({ views: {} });
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSearchStore.getState().setSearch("");
  window.history.replaceState({}, "", "/");
  queryClient.clear();
  vi.restoreAllMocks();
});

describe("claimed comment contract", () => {
  it("uses contracted builders after the exception entries are removed", () => {
    for (const [template, methods] of templates) {
      expect([...getContractedApiMethods(template)].sort()).toEqual(methods);
      expect(() => uncontractedApiPath(template)).toThrow(
        "API contract exception path is not registered",
      );
    }
    const builders = endpoints.develop.w4;
    expect(builders.datasetComments(DATASET)).toBe(SUMMARY);
    expect(builders.rowComments(DATASET, ROW)).toBe(rowUrl(ROW));
    expect(builders.rowComment(DATASET, ROW, "comment")).toBe(
      `${rowUrl(ROW)}comment/`,
    );
  });

  it("reads threads and summaries through claimed hooks", async () => {
    window.history.replaceState({}, "", "/?version=2");
    const { result } = renderHook(
      () => ({
        row: useRowComments(DATASET, ROW, { runId: RUN }),
        summary: useDatasetComments(DATASET, { status: "all", mentions: "me" }),
      }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.row.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.summary.isSuccess).toBe(true));
    expect(result.current.row.data.threads).toEqual([]);
    expect(result.current.row.data.run_id).toBe(RUN);
    expect(result.current.summary.data).toEqual(summary());
    expect(
      adapter.mock.calls.map(([config]) => [config.url, config.params]),
    ).toEqual([
      [rowUrl(ROW), { run_id: RUN, version: 2 }],
      [SUMMARY, { status: "all", mentions: "me" }],
    ]);
    expect(await fetchDatasetComments(DATASET, { status: "open" })).toEqual(
      summary(),
    );
  });

  it("posts replies and mutates through contracted URLs", async () => {
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(
      () => ({
        post: usePostComment(DATASET, ROW),
        patch: usePatchComment(DATASET, ROW),
        remove: useDeleteComment(DATASET, ROW),
      }),
      { wrapper: Wrapper },
    );
    let root;
    await act(async () => {
      root = await result.current.post.mutateAsync({ body: "Hello" });
      const reply = await result.current.post.mutateAsync({
        body: "Reply",
        parent_id: root.id,
      });
      expect(reply.parent_id).toBe(root.id);
      for (const patch of [
        { body: "Revised" },
        { react: "✅" },
        { resolved: true },
      ]) {
        const changed = await result.current.patch.mutateAsync({
          commentId: root.id,
          patch,
        });
        expect(changed.id).toBe(root.id);
        if (patch.body) expect(changed.body).toBe("Revised");
        if (patch.react) expect(changed.reactions).toEqual({ "✅": [ME.id] });
        if (patch.resolved) expect(changed.resolved).toBe(true);
      }
      expect(await result.current.remove.mutateAsync(reply.id)).toEqual({
        deleted: true,
      });
    });
    expect(adapter.mock.calls.map(([config]) => config.method)).toEqual([
      "post",
      "post",
      "patch",
      "patch",
      "patch",
      "delete",
    ]);
    expect(
      adapter.mock.calls.slice(2, 5).map(([config]) => config.url),
    ).toEqual([detailUrl(root), detailUrl(root), detailUrl(root)]);
    expect(invalidate.mock.calls).toEqual(
      Array.from({ length: 6 }, () => [
        [{ queryKey: collabKeys.all(DATASET) }],
        [{ queryKey: rowViewKeys.activity(DATASET, ROW) }],
        [{ queryKey: ["dataset-detail", DATASET], refetchType: "none" }],
        [{ queryKey: [...rowViewKeys.all(DATASET), "row"] }],
      ]).flat(),
    );
  });

  it("sends requests without a claim because comments ship shown", async () => {
    setCollabOfferForTest({ all: false, madeReal: [] });
    const { result } = renderHook(
      () => ({
        row: useRowComments(DATASET, ROW),
        summary: useDatasetComments(DATASET),
        post: usePostComment(DATASET, ROW),
      }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.row.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.summary.isSuccess).toBe(true));
    let posted;
    await act(async () => {
      posted = await result.current.post.mutateAsync({ body: "Yes" });
    });
    expect(posted.body).toBe("Yes");
    expect(await fetchDatasetComments(DATASET)).toEqual(summary());
    expect(adapter.mock.calls.map(([config]) => config.method)).toContain(
      "post",
    );
  });

  it("refreshes the filtered grid and cached footer views after mutations", async () => {
    const { result } = renderHook(
      () => ({
        post: usePostComment(DATASET, ROW),
        other: usePostComment(DATASET, OTHER_ROW),
        patch: usePatchComment(DATASET, ROW),
        remove: useDeleteComment(DATASET, ROW),
      }),
      { wrapper: Wrapper },
    );
    let root;
    await act(async () => {
      root = await result.current.post.mutateAsync({
        body: `Hello @[Reviewer](user:${ME.id})`,
      });
      await result.current.other.mutateAsync({
        body: `Another thread @[Reviewer](user:${ME.id})`,
      });
    });
    const mounted = render(<FooterGrid />, { wrapper: Wrapper });
    const rowsAre = async (ids) => {
      await waitFor(() =>
        expect(screen.getByTestId("grid-rows").textContent).toBe(
          JSON.stringify(ids),
        ),
      );
      expect(screen.getByTestId("grid-count").textContent).toBe(
        String(ids.length),
      );
    };
    const tableReads = () =>
      adapter.mock.calls.filter(([config]) => config.url === TABLE).length;
    await waitFor(() =>
      expect(screen.getByTestId("footer-open-comments").textContent).toBe(
        "2 open comments",
      ),
    );
    fireEvent.click(screen.getByTestId("footer-open-comments"));
    await waitFor(() => expect(tableReads()).toBe(2));
    await rowsAre([ROW, OTHER_ROW]);
    const openFilters = getDataGridFilters(DATASET);
    fireEvent.click(screen.getByTestId("footer-mentions"));
    await waitFor(() => expect(tableReads()).toBe(3));
    await rowsAre([ROW, OTHER_ROW]);
    const mentionFilters = getDataGridFilters(DATASET);
    fireEvent.click(screen.getByTestId("footer-open-comments"));
    await rowsAre([ROW, OTHER_ROW]);
    // Revisit uses the production cache, not a hydratedAt-based test query.
    expect(tableReads()).toBe(3);
    const navKeys = [openFilters, mentionFilters].flatMap((filters) =>
      [ROW, OTHER_ROW].map((id) => rowViewKeys.row(DATASET, id, { filters })),
    );
    navKeys.forEach((key) => queryClient.setQueryData(key, { next: [ROW] }));
    const foreignKey = rowViewKeys.row("another-dataset", ROW, {});
    queryClient.setQueryData(foreignKey, { next: [] });
    await act(async () => {
      await result.current.patch.mutateAsync({
        commentId: root.id,
        patch: { resolved: true },
      });
    });
    // No footer click: the mounted server-side grid must shed the resolved row.
    await rowsAre([OTHER_ROW]);
    expect(gridApi.refreshServerSide.mock.calls).toEqual([[{ purge: true }]]);
    navKeys.forEach((key) =>
      expect(queryClient.getQueryState(key).isInvalidated).toBe(true),
    );
    expect(queryClient.getQueryState(foreignKey).isInvalidated).toBe(false);
    expect(screen.getByTestId("footer-open-comments").textContent).toBe(
      "1 open comment",
    );
    fireEvent.click(screen.getByTestId("footer-mentions"));
    await rowsAre([ROW, OTHER_ROW]);
    expect(tableReads()).toBe(5);
    await act(async () => {
      await result.current.remove.mutateAsync(root.id);
    });
    // Deletion while filtered also refreshes in place.
    await rowsAre([OTHER_ROW]);
    expect(screen.getByTestId("footer-mentions").textContent).toBe(
      "1 mention of you",
    );
    fireEvent.click(screen.getByTestId("footer-open-comments"));
    await waitFor(() => expect(tableReads()).toBe(7));
    await rowsAre([OTHER_ROW]);
    expect(getDataGridFilters(DATASET)).toEqual(openFilters);
    expect(gridApi.refreshServerSide.mock.calls).toEqual([
      [{ purge: true }],
      [{ purge: true }],
    ]);
    mounted.unmount();
    await act(async () => {
      await result.current.post.mutateAsync({ body: "After unmount" });
    });
    expect(gridApi.refreshServerSide).toHaveBeenCalledTimes(2);
  });
});
