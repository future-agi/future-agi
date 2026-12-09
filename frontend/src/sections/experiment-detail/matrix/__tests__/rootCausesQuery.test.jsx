import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
  focusManager,
  onlineManager,
} from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { handleError } from "src/utils/queryErrorHandler";
import { ROOT_CAUSES_ROLE } from "../rootCausesQuery";
import { useRootCauses } from "../useMatrixData";

const { get, enqueueSnackbar } = vi.hoisted(() => ({
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
}));

const DATASET = "241d0000-0000-4000-8000-000000000001";
const RUN_A = "241d0000-0000-4000-8000-000000000002";
const RUN_B = "241d0000-0000-4000-8000-000000000003";
const roster = {
  datasetId: DATASET,
  runIds: [RUN_A, RUN_B],
  baselineId: RUN_A,
};
const reordered = { ...roster, runIds: [RUN_B, RUN_A] };
const newBaseline = { ...roster, baselineId: RUN_B };
const url = `/model-hub/datasets/${DATASET}/results/analysis/`;
const paramsFor = ({ runIds, baselineId }) => ({
  runs: runIds.join(","),
  baseline: baselineId,
  include: "root_causes",
});
const prefix = ["develop", "analysis"];
const keyFor = (scope) => [...prefix, DATASET, "root_causes", paramsFor(scope)];
const queryFor = (client, scope) =>
  client.getQueryCache().find({ queryKey: keyFor(scope), exact: true });

const clients = [];
function makeClient() {
  const client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: {
      queries: {
        staleTime: 5_000,
        gcTime: 60_000,
        refetchOnWindowFocus: true,
        refetchOnMount: true,
        refetchOnReconnect: true,
        retry: 1,
        retryDelay: 0, // Keep the app's one retry, without its timer delay.
      },
    },
  });
  clients.push(client);
  return client;
}

function sameParams(actual, expected) {
  return (
    actual &&
    Object.keys(actual).length === Object.keys(expected).length &&
    Object.entries(expected).every(([key, value]) => actual[key] === value)
  );
}
const attempts = (scope) =>
  get.mock.calls.filter(
    ([path, { params }]) =>
      path === url && sameParams(params, paramsFor(scope)),
  ).length;

const analysis = (name) => ({
  pattern: { label: name },
  causes: [{ id: name, reason: `Cause from ${name}` }],
});
const refuse = (name) => ({
  statusCode: 500,
  message: `Analysis failed for ${name}`,
  result: `Analysis failed for ${name}`,
});

function mockTransport(...initialReplies) {
  const replies = new Map(initialReplies);
  get.mockImplementation(async (path, { params }) => {
    const scope = [...replies.keys()].find((s) =>
      sameParams(params, paramsFor(s)),
    );
    if (path !== url || !scope)
      throw new Error(`Unexpected GET ${path} (${JSON.stringify(params)})`);
    const reply = await replies.get(scope);
    if (reply.statusCode) throw reply;
    return {
      data: {
        result: { pattern: reply.pattern, root_causes: reply.causes },
      },
    };
  });
  return (scope, reply) => replies.set(scope, reply);
}

// eslint-disable-next-line react/prop-types -- test-only reader
function Reader({ id, scope, enabled = true, role, onLayout }) {
  const { data, error, status, fetchStatus, refetch } = useRootCauses(scope, {
    enabled,
    role,
  });
  React.useLayoutEffect(() => {
    onLayout?.(refetch);
  }, [onLayout, refetch]);
  return (
    <output data-testid={id}>
      {JSON.stringify({ data: data ?? null, error, status, fetchStatus })}
    </output>
  );
}

function mountReaders() {
  const a = makeClient();
  const b = makeClient();
  const tree = (aReaders, bReaders) => (
    <React.StrictMode>
      <QueryClientProvider client={a}>
        {aReaders.map(({ id, ...props }) => (
          <Reader key={id} id={id} {...props} />
        ))}
      </QueryClientProvider>
      <QueryClientProvider client={b}>
        {bReaders.map(({ id, ...props }) => (
          <Reader key={id} id={id} {...props} />
        ))}
      </QueryClientProvider>
    </React.StrictMode>
  );
  const view = render(tree([], []));
  return {
    a,
    b,
    commit: (aReaders, bReaders = []) =>
      view.rerender(tree(aReaders, bReaders)),
    unmount: view.unmount,
  };
}

const read = (id) => JSON.parse(screen.getByTestId(id).textContent);
const success = (data) => ({
  data,
  error: null,
  status: "success",
  fetchStatus: "idle",
});
const failure = (error) => ({
  data: null,
  error,
  status: "error",
  fetchStatus: "idle",
});

function expectAttempts(otherScope, first, second) {
  expect(attempts(roster), "GETs for the original exact key").toBe(first);
  expect(attempts(otherScope), "GETs for the other exact key").toBe(second);
  expect(get).toHaveBeenCalledTimes(first + second);
}

afterEach(() => {
  cleanup();
  for (const client of clients.splice(0)) client.clear();
  get.mockReset();
  enqueueSnackbar.mockReset();
  vi.restoreAllMocks();
});

it.each([
  ["reordered runs", reordered],
  ["a different baseline", newBaseline],
])(
  "a12 isolates client data and errors and refetches exact active keys with %s",
  async (_name, otherScope) => {
    const originalA = analysis("client A original");
    const otherA = analysis("client A variant");
    const originalB = analysis("client B original");
    const errorB = refuse("client B variant");
    const setReply = mockTransport([roster, originalA], [otherScope, otherA]);
    const { a, b, commit } = mountReaders();
    const readersA = [
      { id: "a1", scope: roster },
      { id: "a2", scope: otherScope },
    ];
    const readersB = [
      { id: "b1", scope: roster },
      { id: "b2", scope: otherScope },
    ];

    commit(readersA);
    await waitFor(() => {
      expect(read("a1")).toEqual(success(originalA));
      expect(read("a2")).toEqual(success(otherA));
    });
    expectAttempts(otherScope, 1, 1);

    // Same keys in a second provider must not reuse the first client's cache.
    setReply(roster, originalB);
    setReply(otherScope, errorB);
    commit(readersA, readersB);
    await waitFor(() => {
      expect(read("b1")).toEqual(success(originalB));
      expect(read("b2")).toEqual(failure(errorB));
    });
    expect(read("a1")).toEqual(success(originalA));
    expect(read("a2")).toEqual(success(otherA));
    expectAttempts(otherScope, 2, 3); // Client B's variant chain retries once.
    expect(enqueueSnackbar).toHaveBeenCalledExactlyOnceWith(
      "Something went wrong",
      { variant: "error" },
    );

    const refreshedOriginalA = analysis("client A refreshed original");
    const refreshedOtherA = analysis("client A refreshed variant");
    setReply(roster, refreshedOriginalA);
    setReply(otherScope, refreshedOtherA);
    await act(() => a.invalidateQueries({ queryKey: prefix }));
    await waitFor(() => {
      expect(read("a1")).toEqual(success(refreshedOriginalA));
      expect(read("a2")).toEqual(success(refreshedOtherA));
    });
    expect(read("b1")).toEqual(success(originalB));
    expect(read("b2")).toEqual(failure(errorB));
    expectAttempts(otherScope, 3, 4);

    const refreshedOriginalB = analysis("client B refreshed original");
    const refreshedOtherB = analysis("client B recovered variant");
    setReply(roster, refreshedOriginalB);
    setReply(otherScope, refreshedOtherB);
    await act(() => b.invalidateQueries({ queryKey: prefix }));
    await waitFor(() => {
      expect(read("b1")).toEqual(success(refreshedOriginalB));
      expect(read("b2")).toEqual(success(refreshedOtherB));
    });
    expect(read("a1")).toEqual(success(refreshedOriginalA));
    expect(read("a2")).toEqual(success(refreshedOtherA));
    expectAttempts(otherScope, 4, 5);
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  },
);

it("a12 keeps one observer per exact key and client until the last StrictMode reader leaves", async () => {
  const original = analysis("original");
  const other = analysis("reordered");
  let release;
  const held = new Promise((resolve) => {
    release = resolve;
  });
  mockTransport(
    [roster, held.then(() => original)],
    [reordered, held.then(() => other)],
  );
  const { a, b, commit, unmount } = mountReaders();
  const leaders = [
    { id: "leader1", scope: roster },
    { id: "leader2", scope: reordered },
  ];
  const followers = [
    { id: "follower1", scope: roster },
    { id: "follower2", scope: reordered },
  ];
  const observerCounts = () =>
    [a, b].map((client) =>
      [roster, reordered].map((scope) =>
        queryFor(client, scope)?.getObserversCount(),
      ),
    );

  // Distinct ids are required by the DOM harness even across providers.
  const forB = (readers) =>
    readers.map((reader) => ({ ...reader, id: `${reader.id}-b` }));
  const both = [...leaders, ...followers];
  commit(leaders, forB(leaders));
  await waitFor(() => expectAttempts(reordered, 2, 2));
  const one = [
    [1, 1],
    [1, 1],
  ];
  expect(observerCounts()).toEqual(one);

  commit(both, forB(both)); // Followers join all four flights before they settle.
  expectAttempts(reordered, 2, 2);
  await act(async () => release());
  await waitFor(() => {
    expect(read("leader1")).toEqual(success(original));
    expect(read("leader2-b")).toEqual(success(other));
    expect(read("follower1")).toEqual(success(original));
    expect(read("follower2-b")).toEqual(success(other));
  });
  const countsWithFollowers = observerCounts();

  const disabledFollowers = followers.map((reader) => ({
    ...reader,
    enabled: false,
  }));
  commit(disabledFollowers, forB(disabledFollowers));
  await waitFor(() => {
    expect(observerCounts()).toEqual(one);
    for (const client of [a, b]) {
      for (const scope of [roster, reordered]) {
        expect(queryFor(client, scope)?.isActive()).toBe(false);
      }
    }
  });
  expect(read("follower1")).toEqual(success(original));
  expect(read("follower2-b")).toEqual(success(other));
  expectAttempts(reordered, 2, 2); // One GET per exact key per client.
  unmount();
  await waitFor(() =>
    expect(observerCounts()).toEqual([
      [0, 0],
      [0, 0],
    ]),
  );

  expect(
    countsWithFollowers,
    "active observers while both readers are mounted",
  ).toEqual(one);
});

it("a12 does not fetch again when a follower joins a stale successful key", async () => {
  const data = analysis("already fetched");
  mockTransport([roster, data]);
  const { a, commit } = mountReaders();
  const leader = { id: "leader", scope: roster };
  const follower = { id: "follower", scope: roster };
  commit([leader]);
  await waitFor(() => expect(read("leader")).toEqual(success(data)));
  expect(attempts(roster)).toBe(1);

  // The query's 30s freshness would already suppress a fetch on a fresh key.
  const fetchedAt = a.getQueryState(keyFor(roster)).dataUpdatedAt;
  vi.spyOn(Date, "now").mockReturnValue(fetchedAt + 31_000);
  commit([leader, follower]);
  await waitFor(() => expect(read("follower")).toEqual(success(data)));
  expect(attempts(roster), "GETs after the stale key gained a follower").toBe(
    1,
  );
});

it("a12 does not start another retry chain when a follower joins a settled error", async () => {
  const error = refuse("already settled");
  mockTransport([roster, error]);
  const { commit } = mountReaders();
  const leader = { id: "leader", scope: roster };
  const follower = { id: "follower", scope: roster };
  commit([leader]);
  await waitFor(() => expect(read("leader")).toEqual(failure(error)));
  expect(attempts(roster)).toBe(2);
  expect(enqueueSnackbar).toHaveBeenCalledTimes(1);

  commit([leader, follower]);
  await waitFor(() => expect(read("follower")).toEqual(failure(error)));
  expect(attempts(roster), "GETs after the error key gained a follower").toBe(
    2,
  );
  expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
});

it.each(["before the response", "while the retry is paused"])(
  "settles the last in-flight refusal without retrying when demand ends %s",
  async (when) => {
    const message =
      "Immutable run evidence is incomplete or incompatible with analysis.";
    const evidence = { statusCode: 409, message, result: message };
    let reject;
    const held = new Promise((_, fail) => {
      reject = fail;
    });
    mockTransport([roster, analysis("unexpected retry")]);
    get.mockReturnValueOnce(held);
    const { a, commit } = mountReaders();
    const terminal = vi.spyOn(a.getQueryCache().config, "onError");
    const drawer = {
      id: "drawer",
      scope: roster,
      role: ROOT_CAUSES_ROLE.MATRIX_DRAWER,
    };
    const disabled = { id: "disabled", scope: roster, enabled: false };
    commit([drawer, disabled]);
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    const query = queryFor(a, roster);
    const paused = when === "while the retry is paused";

    try {
      if (paused) {
        focusManager.setFocused(false);
        await act(async () => reject(evidence));
        await waitFor(() => expect(query.state.fetchStatus).toBe("paused"));
        expect(query.state.fetchFailureReason).toBe(evidence);
        expect(terminal).not.toHaveBeenCalled();
      }
      commit([disabled]);
      await waitFor(() => expect(query.isActive()).toBe(false));
      expect(query.getObserversCount()).toBe(1);
      expect(query.state.fetchStatus).toBe(paused ? "paused" : "fetching");
      expect(terminal).not.toHaveBeenCalled();
      await act(async () => {
        if (paused) focusManager.setFocused(true);
        else reject(evidence);
      });
      await waitFor(() => expect(query.state.fetchStatus).toBe("idle"));
      expect(get).toHaveBeenCalledTimes(1);
      expect(query.state.error).toBe(evidence);
      expect(query.meta.errorHandled).toBe(false);
      expect(terminal).toHaveBeenCalledExactlyOnceWith(evidence, query);
      expect(enqueueSnackbar).toHaveBeenCalledExactlyOnceWith(message, {
        variant: "error",
      });
    } finally {
      focusManager.setFocused(undefined);
    }
  },
);

it("does not start a queued read on reconnect after demand ends", async () => {
  const { a, commit } = mountReaders();
  const terminal = vi.spyOn(a.getQueryCache().config, "onError");
  const reader = { id: "reader", scope: roster };
  mockTransport([roster, analysis("unexpected read")]);
  onlineManager.setOnline(false);
  try {
    commit([reader]);
    const query = queryFor(a, roster);
    await waitFor(() => {
      expect(query.isActive()).toBe(true);
      expect(query.state.fetchStatus).toBe("paused");
    });
    expect(get).not.toHaveBeenCalled();
    commit([{ ...reader, enabled: false }]);
    await waitFor(() => expect(query.isActive()).toBe(false));
    await act(async () => onlineManager.setOnline(true));
    await waitFor(() => expect(query.state.fetchStatus).toBe("idle"));
    expect(get).not.toHaveBeenCalled();
    expect(query.state.error).toBeNull();
    expect(terminal).not.toHaveBeenCalled();
  } finally {
    onlineManager.setOnline(true);
  }
});

it("blocks a saved refetch in the commit that disables its reader", async () => {
  const data = analysis("original");
  mockTransport([roster, data]);
  const { a, commit } = mountReaders();
  const capture = vi.fn();
  const reader = { id: "reader", scope: roster };
  commit([{ ...reader, onLayout: capture }]);
  await waitFor(() => expect(read(reader.id)).toEqual(success(data)));
  expect(get).toHaveBeenCalledTimes(1);
  const [savedRefetch] = capture.mock.lastCall;
  const refetchInLayout = vi.fn(() => savedRefetch());
  commit([{ ...reader, enabled: false, onLayout: refetchInLayout }]);
  expect(refetchInLayout).toHaveBeenCalledTimes(1);
  await act(async () => {
    await refetchInLayout.mock.results[0].value;
    await savedRefetch();
  });
  expect(get).toHaveBeenCalledTimes(1);

  commit([reader]);
  await waitFor(() => expect(queryFor(a, roster).isActive()).toBe(true));
  await act(() => savedRefetch());
  expect(get).toHaveBeenCalledTimes(2);
});
