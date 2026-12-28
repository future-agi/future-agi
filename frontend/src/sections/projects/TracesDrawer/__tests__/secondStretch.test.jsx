import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  app,
  nearEnd,
  page,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsTurns,
  traceRows,
  TRACE,
  turnsShown,
  upTo,
} from "./session.fixture";
import { QueryClient } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import TracesDrawer from "../TracesDrawer";

// A session opened at a turn far down: its page stands as a second stretch
// after the first one, and both of them grow.

const A = SESSION(1);
const B = SESSION(2);
const drawer = (props = {}) => (
  <TracesDrawer
    open
    onClose={vi.fn()}
    projectId={PROJECT}
    rowData={{ session_id: A }}
    {...props}
  />
);
const at = (n) => ({ at: { traceId: TRACE(n), turn: n } });
const button = (name) => screen.getByRole("button", { name });
const pagesOf = (server, id = 0) =>
  server
    .words()
    .filter((one) => one.startsWith("page") && one.endsWith(`of ${id}`))
    .map((one) => Number(one.split(" ")[1]));
/** Opens a session of `of` turns by the link of its turn `n`. */
const openAt = async (n, of) => {
  const server = serve({ sessions: { [A]: traceRows(of) } });
  render(drawer(at(n)));
  await waitFor(() => expect(turnsShown()).toContain(n));
  return server;
};
const hole = () => screen.queryByTestId("session-hole");

beforeEach(resetApp);

describe("The turns after a second stretch", () => {
  it("come in as one reads on, also once the first one has reached it", async () => {
    const server = await openAt(25, 60);
    expect(pagesOf(server)).toEqual([0, 2]);
    fireEvent.click(button("Turns 11 to 20 are not loaded yet"));
    await waitFor(() => expect(hole()).toBeNull());
    expect(pagesOf(server)).toEqual([0, 2, 1]);
    await nearEnd();
    await waitFor(() => expect(pagesOf(server)).toEqual([0, 2, 1, 3]));
    await screen.findByText("Turns 41 to 60 are not loaded yet");
    await nearEnd();
    await screen.findByText("Turns 51 to 60 are not loaded yet");
    await nearEnd();
    await waitFor(() =>
      expect(screen.queryByText(/are not loaded yet/)).toBeNull(),
    );
    // Each page once, and none after the last one.
    await nearEnd();
    expect(pagesOf(server)).toEqual([0, 2, 1, 3, 4, 5]);
  });

  it("say so when they could not be loaded, and are asked for again", async () => {
    const server = await openAt(45, 120);
    const again = server.refuse(page(5));
    await nearEnd();
    expect(await screen.findByText(/Couldn't load more traces/)).toBeVisible();
    const asked = pagesOf(server).length;
    // It does not try by itself over and over.
    await nearEnd();
    expect(pagesOf(server)).toHaveLength(asked);
    again();
    fireEvent.click(button("Retry"));
    await screen.findByText("Turns 61 to 120 are not loaded yet");
    expect(screen.queryByText(/Couldn't load more traces/)).toBeNull();
    expect(hole()).toHaveTextContent("Turns 11 to 40 are not loaded.");
    await nearEnd();
    await screen.findByText("Turns 71 to 120 are not loaded yet");
  });

  it("are counted once when all of them are loaded", async () => {
    await openAt(45, 300);
    fireEvent.click(within(hole()).getByRole("button", { name: "Load" }));
    expect(
      await screen.findByText(
        /Turns 201 to 300 are not loaded\. This screen holds 200 traces at a time\./,
      ),
    ).toBeInTheDocument();
    fireEvent.click(button("Add to dataset"));
    expect(await screen.findByTestId("add-dataset")).toBeInTheDocument();
    expect(app.dataset.selectedTraces).toEqual(upTo(200).map(TRACE));
  });
});

describe("The next session of an opener's list", () => {
  it("is not read ahead over and over when that has failed", async () => {
    const server = serve({
      sessions: { [A]: traceRows(3), [B]: traceRows(2) },
    });
    const again = server.refuse(page(0, B));
    // The opener makes its list anew each time it is drawn.
    const list = (extra) => ({
      walk: { index: 0, total: 2, prevId: null, nextId: B, onOpen: vi.fn() },
      ...extra,
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const view = render(drawer(list()), { queryClient });
    await showsTurns([1, 2, 3]);
    await waitFor(() =>
      expect(
        queryClient.getQueryCache().find({
          predicate: ({ queryKey, state }) =>
            queryKey.includes(B) && state.status === "error",
        }),
      ).toBeDefined(),
    );
    view.rerender(drawer(list()));
    view.rerender(drawer(list()));
    expect(pagesOf(server, 1)).toEqual([0]);
    // Opened it is asked for again.
    again();
    view.rerender(drawer(list({ rowData: { session_id: B } })));
    await showsTurns([1, 2]);
  });
});
