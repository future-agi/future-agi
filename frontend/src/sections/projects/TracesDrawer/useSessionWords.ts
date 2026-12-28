import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  useInfiniteQuery,
  useQueries,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { useWorkspace as useWorkspaceJs } from "src/contexts/WorkspaceContext";
import type { CaptureCoverageApi } from "src/generated/api-contracts/api.schemas";
import { endpoints, readQuery } from "src/utils/axios";
import type { Exchange, SessionWords, Stretch } from "./screenTypes";
import {
  exchangeOf,
  factsOf,
  type SessionSummary,
  type SessionTraceRow,
} from "./sessionModel";
import { MAX_LOADED_TRACES } from "./sessionView";

// The words of a session: its traces from the session query, ten a page, the
// oldest first, up to MAX_LOADED_TRACES.
//
// The first stretch begins at the first trace. A turn further down can be
// asked for by its place (`loadAt`): its page stands as a second stretch until
// the first one reaches it. A trace's number is its place in the session, so
// it never changes when a page arrives.
//
// The first page is asked for alone. Which sessions stand before and after
// this one in the list it was opened from (`navigationContext`) is a request
// of its own, sent once the words are on the screen, and only where the opener
// does not know them (`besideKnown`).

export const PAGE_SIZE = 10;
// What was asked for ahead, or a moment ago, is not asked for again.
const FRESH_MS = 30_000;
// The states of the screen say what failed, so no message pops up as well.
const meta = { errorHandled: true };

interface SessionMetadata extends SessionSummary {
  session_id?: string | null;
  next_session_id?: string | null;
  previous_session_id?: string | null;
}

interface SessionPage {
  data?: {
    result?: {
      session_metadata?: SessionMetadata | null;
      capture_coverage?: CaptureCoverageApi | null;
      response?: SessionTraceRow[] | null;
      next?: boolean;
    } | null;
  } | null;
}

/** The list a session was opened from, as the server walks through it. */
interface NavigationContext {
  workspace_id?: string | null;
  project_id?: string | null;
  filters?: unknown;
  sort_params?: unknown;
}

interface Asked {
  sessionId: string | null | undefined;
  /** undefined: opened without a list. null: a list that can't be told; then
   * nothing is read. */
  navigationContext?: object | null;
  userId?: string;
}

const useWorkspace = useWorkspaceJs as unknown as () => {
  currentWorkspaceId?: string | null;
};
const read = readQuery as unknown as (
  url: string,
  config: { params: Record<string, unknown>; signal?: AbortSignal },
) => Promise<SessionPage>;

const resultOf = (page: SessionPage | undefined) => page?.data?.result;
const rowsOf = (page: SessionPage | undefined) =>
  resultOf(page)?.response ?? [];
const countRows = (pages: SessionPage[] | undefined) =>
  pages?.reduce((count, page) => count + rowsOf(page).length, 0) ?? 0;

const readPage = (sessionId: string, page: number, signal?: AbortSignal) =>
  read(endpoints.project.traceSessionQuery(sessionId), {
    params: { page_number: page, page_size: PAGE_SIZE, navigation: "none" },
    signal,
  });

const keyOf = (
  { sessionId, navigationContext, userId }: Asked,
  workspaceId: string | null | undefined,
) => [
  "traceSession",
  "words",
  sessionId,
  userId,
  workspaceId,
  navigationContext,
];

// A list belongs to the workspace it was read in: none of its sessions is
// asked for in another one.
function isInScope(
  context: object | null | undefined,
  workspaceId: string | null | undefined,
): boolean {
  if (context === undefined) return true;
  const list = context as NavigationContext | null;
  return Boolean(
    workspaceId &&
      list?.workspace_id === workspaceId &&
      (list.project_id === null ||
        (typeof list.project_id === "string" && list.project_id)) &&
      Array.isArray(list.filters) &&
      Array.isArray(list.sort_params),
  );
}

const nextPage = (page: SessionPage, _: unknown, param: number) =>
  resultOf(page)?.next ? param + 1 : null;

/** Reads the first words of a session before it is opened: when the mouse
 * rests on its card, and of the next one in a list. Resolves once they are
 * here, or can't be had. */
export async function readAhead(
  client: QueryClient,
  asked: Asked,
  workspaceId: string | null | undefined,
): Promise<void> {
  const { sessionId, navigationContext } = asked;
  if (!sessionId || !isInScope(navigationContext, workspaceId)) return;
  const queryKey = keyOf(asked, workspaceId);
  // What has just failed is asked for again once it is opened, not before.
  const state = client.getQueryState(queryKey);
  if (
    state?.status === "error" &&
    Date.now() - state.errorUpdatedAt < FRESH_MS
  ) {
    return;
  }
  await client.prefetchInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam, signal }) => readPage(sessionId, pageParam, signal),
    initialPageParam: 0,
    getNextPageParam: nextPage,
    staleTime: FRESH_MS,
    meta,
  });
}

/** Takes back what was asked for ahead and is still on its way, unless a
 * screen waits for it by now. */
export function dropAhead(
  client: QueryClient,
  asked: Asked,
  workspaceId: string | null | undefined,
): void {
  const queryKey = keyOf(asked, workspaceId);
  const query = client.getQueryCache().find({ queryKey, exact: true });
  if (!query || query.getObserversCount() > 0) return;
  client.cancelQueries({ queryKey, exact: true });
}

// True once what `id` stands for has been drawn and the browser had the time
// to show it. What is asked for after the words waits for this.
export function useDrawn(id: string | null): boolean {
  const [drawn, setDrawn] = useState<string | null>(null);
  useEffect(() => {
    if (!id) return undefined;
    let timer: ReturnType<typeof setTimeout>;
    const frame = requestAnimationFrame(() => {
      timer = setTimeout(() => setDrawn(id), 0);
    });
    return () => {
      cancelAnimationFrame(frame);
      clearTimeout(timer);
    };
  }, [id]);
  return id !== null && drawn === id;
}

interface Refusal {
  statusCode?: number;
  response?: { status?: number };
  result?: unknown;
}
// The server answers a session that isn't in this workspace, or was deleted,
// with a 400 of its own words.
function isMissing(error: unknown): boolean {
  const refusal = error as Refusal | null;
  const status = refusal?.statusCode ?? refusal?.response?.status;
  return (
    status === 404 ||
    (status === 400 && /session not found/i.test(String(refusal?.result ?? "")))
  );
}

interface SecondStretch {
  sessionId: string;
  // Its pages, both of them included.
  from: number;
  to: number;
}

const range = (from: number, to: number) =>
  Array.from({ length: Math.max(0, to - from + 1) }, (_, k) => from + k);

/** `open`: false stops what is still being loaded page by page. `besideKnown`:
 * the opener knows the sessions before and after it, nobody else is asked. */
export default function useSessionWords(
  asked: Asked & { open: boolean; besideKnown?: boolean },
): SessionWords & {
  /** The words were asked for ahead, or are on the screen: the next of a list
   * may be read. */
  drawn: boolean;
  /** How many eval results the whole session has: null where they could not be
   * counted, undefined where the server does not say it. */
  evalTotal: number | null | undefined;
  /** Resolves once they are here, or can't be had. */
  readAhead(sessionId: string | null | undefined): Promise<void>;
} {
  const { sessionId, navigationContext, userId, open, besideKnown } = asked;
  const client = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const hasList = navigationContext !== undefined && !besideKnown;
  const inScope = isInScope(navigationContext, currentWorkspaceId);
  const queryKey = keyOf(asked, currentWorkspaceId);

  const {
    data: queryData,
    isPlaceholderData,
    isLoading,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    isError,
    error,
    refetch,
  } = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }): Promise<SessionPage> => {
      if (!inScope) throw new Error("Session list workspace changed");
      // A page of the second stretch is here already.
      const have = client.getQueryData<SessionPage>([
        ...queryKey,
        "page",
        pageParam,
      ]);
      return have
        ? Promise.resolve(have)
        : readPage(sessionId as string, pageParam);
    },
    initialPageParam: 0,
    getNextPageParam: nextPage,
    enabled: Boolean(sessionId) && inScope,
    staleTime: FRESH_MS,
    // The pages that are here are not read again on every change of tab.
    refetchOnWindowFocus: false,
    meta,
  });
  // A query that is switched off can hold data, and what stands in for data
  // that is on its way is another session's: neither is shown.
  const data = inScope && !isPlaceholderData ? queryData : undefined;
  const pages = data?.pages;
  const firstPages = pages?.length ?? 0;

  // ---- The second stretch ----
  const [stretch, setStretch] = useState<SecondStretch | null>(null);
  const far =
    stretch && stretch.sessionId === sessionId && stretch.to >= firstPages
      ? stretch
      : null;
  const pageQuery = (page: number) => ({
    queryKey: [...queryKey, "page", page],
    queryFn: () => readPage(sessionId as string, page),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    meta,
  });
  // The page asked for by its place that could not be loaded.
  const [lost, setLost] = useState<{ sessionId: string; page: number } | null>(
    null,
  );
  const lostPage =
    lost && lost.sessionId === sessionId && lost.page >= firstPages
      ? lost.page
      : null;
  const farPages = far ? range(Math.max(far.from, firstPages), far.to) : [];
  const farData = useQueries({
    queries: farPages.map((page) => ({
      ...pageQuery(page),
      enabled: inScope && firstPages > 0,
    })),
    combine: (results) => ({
      pages: results.map((result) => result.data),
      failed: results.some((result) => result.isError),
      fetching: results.some((result) => result.isFetching),
    }),
  });

  // ---- The rows as turns ----
  // An object stays the same for as long as its row does, so a page that
  // arrives, or the words read again without a change, draw nothing anew.
  const made = useRef(new WeakMap<SessionTraceRow, Exchange>());
  const farKey = farPages.join();
  const { exchanges, loaded } = useMemo(() => {
    const turns: Exchange[] = [];
    const parts: [number, number][] = [];
    const add = (page: SessionPage | undefined, from: number) => {
      rowsOf(page).forEach((row, k) => {
        const index = from + k;
        let turn = made.current.get(row);
        if (turn?.index !== index) {
          turn = exchangeOf(row, index);
          made.current.set(row, turn);
        }
        turns.push(turn);
        const last = parts.at(-1);
        if (last && last[1] === index - 1) last[1] = index;
        else parts.push([index, index]);
      });
    };
    let at = 0;
    pages?.forEach((page) => {
      add(page, at);
      at += rowsOf(page).length;
    });
    farKey
      .split(",")
      .filter(Boolean)
      .forEach((page, k) => add(farData.pages[k], Number(page) * PAGE_SIZE));
    return { exchanges: turns, loaded: parts as Stretch[] };
  }, [pages, farKey, farData.pages]);
  const count = exchanges.length;
  // How many turns of the second stretch the first one does not hold when it
  // is that many pages long. The newest, for a run that lasts.
  const beyond = useRef<(firstPages: number) => number>(() => 0);
  beyond.current = (reached) =>
    farPages.reduce(
      (sum, page, k) =>
        page < reached ? sum : sum + rowsOf(farData.pages[k]).length,
      0,
    );

  // ---- Every page there is ----
  // The id of the only run that may go on; each page asks for it, so a new
  // number stops the run after the page that is on its way.
  const lastRun = useRef(0);
  const [running, setRunning] = useState<{
    run: number;
    sessionId: string;
  } | null>(null);
  // Derived, so closing or another session hides it at once, also while a run
  // that was stopped waits for its last page.
  const loadingAll =
    open && running !== null && running.sessionId === sessionId;
  useEffect(
    () => () => {
      lastRun.current += 1;
    },
    [open, sessionId],
  );
  const loadAll = async () => {
    if (loadingAll || !data || !sessionId || count >= MAX_LOADED_TRACES) return;
    const run = lastRun.current + 1;
    lastRun.current = run;
    setLost(null);
    setRunning({ run, sessionId });
    try {
      // cancelRefetch: false joins a page that is on its way.
      let result = await fetchNextPage({ cancelRefetch: false });
      while (
        run === lastRun.current &&
        !result?.isError &&
        result?.hasNextPage &&
        countRows(result?.data?.pages) +
          beyond.current(result?.data?.pages.length ?? 0) <
          MAX_LOADED_TRACES
      ) {
        result = await fetchNextPage({ cancelRefetch: false });
      }
    } finally {
      // Only this run's: a newer one keeps its own.
      setRunning((was) => (was?.run === run ? null : was));
    }
  };

  const canLoadMore = Boolean(data) && Boolean(hasNextPage);
  const loadNext = () => {
    if (
      !data ||
      isFetchingNextPage ||
      isLoading ||
      loadingAll ||
      count >= MAX_LOADED_TRACES
    ) {
      return;
    }
    fetchNextPage();
  };
  const loadPage = async (page: number) => {
    if (!data || !sessionId || page < firstPages || farPages.includes(page)) {
      return;
    }
    setLost(null);
    if (page === firstPages) {
      await fetchNextPage({ cancelRefetch: false });
      return;
    }
    if (count >= MAX_LOADED_TRACES) return;
    try {
      await client.fetchQuery(pageQuery(page));
    } catch (failure) {
      setLost({ sessionId, page });
      throw failure;
    }
    setStretch((was) => {
      const beside =
        was?.sessionId === sessionId &&
        page >= was.from - 1 &&
        page <= was.to + 1;
      return beside
        ? {
            ...was,
            from: Math.min(was.from, page),
            to: Math.max(was.to, page),
          }
        : { sessionId, from: page, to: page };
    });
  };
  const loadAt = async (index: number) => {
    // The turn after the last one that is here is on the page after the last
    // one, however many turns that held, and nowhere when it was the last.
    const isNext = index === (loaded.at(-1)?.[1] ?? -1) + 1;
    if (!isNext) await loadPage(Math.floor(index / PAGE_SIZE));
    else if (!far) await loadPage(firstPages);
    else if (resultOf(farData.pages.at(-1))?.next) await loadPage(far.to + 1);
  };
  // refetch() reads the pages again that are here. Where a later one failed
  // that one is asked for again.
  const retry = () => {
    if (lostPage !== null) {
      loadPage(lostPage).catch(() => {});
      if (!isError) return;
    }
    if (count > 0 && canLoadMore) {
      fetchNextPage({ cancelRefetch: false });
      return;
    }
    refetch();
  };

  // ---- The sessions before and after it ----
  // A session that could not be loaded has a way on as well.
  const settled = useDrawn((data || isError) && sessionId ? sessionId : null);
  const drawn = settled && Boolean(data);
  const near = useQuery({
    queryKey: [
      "traceSession",
      "neighbours",
      sessionId,
      userId,
      currentWorkspaceId,
      navigationContext,
    ],
    queryFn: () =>
      read(endpoints.project.traceSessionQuery(sessionId), {
        params: {
          navigation: "only",
          ...(userId ? { user_id: userId } : {}),
          navigation_context: JSON.stringify(navigationContext),
        },
      }),
    enabled: hasList && inScope && settled,
    staleTime: FRESH_MS,
    refetchOnWindowFocus: false,
    meta,
  });
  const beside =
    hasList && inScope && !near.isPlaceholderData
      ? resultOf(near.data)?.session_metadata
      : undefined;
  let nearState: SessionWords["neighbours"]["state"] = "none";
  if (hasList && inScope) {
    if (beside) nearState = "ready";
    else nearState = near.isError ? "failed" : "waiting";
  }

  const first = resultOf(pages?.[0]);
  const coverage = first?.capture_coverage ?? null;
  const metadata = first?.session_metadata;
  const facts = useMemo(
    () => factsOf(metadata, Boolean(coverage)),
    [metadata, coverage],
  );
  let status: SessionWords["status"] = "waiting";
  if (!inScope) status = "missing";
  else if (data) status = "ready";
  else if (isError) status = isMissing(error) ? "missing" : "failed";

  return {
    status,
    exchanges,
    loaded,
    // New traces can come in while one reads.
    total: data
      ? Math.max(facts?.traces ?? 0, (loaded.at(-1)?.[1] ?? -1) + 1)
      : null,
    facts,
    coverage,
    neighbours: {
      state: nearState,
      prevId: beside?.previous_session_id ?? null,
      nextId: beside?.next_session_id ?? null,
      again: () => {
        near.refetch();
      },
    },
    pageFailed:
      Boolean(data) &&
      (Boolean(isError) || farData.failed || lostPage !== null),
    loadingMore: isFetchingNextPage || farData.fetching,
    loadingAll,
    full: count >= MAX_LOADED_TRACES,
    loadNext,
    loadAt,
    loadAll,
    retry,
    drawn,
    evalTotal: metadata?.total_evals,
    readAhead: useCallback(
      (id: string | null | undefined) =>
        readAhead(
          client,
          { sessionId: id, navigationContext, userId },
          currentWorkspaceId,
        ),
      [client, navigationContext, userId, currentWorkspaceId],
    ),
  };
}
