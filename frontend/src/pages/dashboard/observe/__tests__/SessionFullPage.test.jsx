import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  app,
  nearEnd,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsTurns,
  TRACE,
  traceRows,
} from "src/sections/projects/TracesDrawer/__tests__/session.fixture";
import { Route, Routes, useLocation } from "react-router-dom";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { setTopicsLiveOverride } from "src/sections/topics/topicsLiveFlag";
import SessionFullPage from "../SessionFullPage";

const A = SESSION(1);
const Sessions = () => <p>{`The list at ${useLocation().pathname}`}</p>;
const open = (query = "", id = A) => {
  window.history.pushState(
    {},
    "",
    `/dashboard/observe/${PROJECT}/session/${id}${query}`,
  );
  return render(
    <Routes>
      <Route
        path="/dashboard/observe/:observeId/session/:sessionId"
        element={<SessionFullPage />}
      />
      <Route
        path="/dashboard/observe/:observeId/sessions"
        element={<Sessions />}
      />
    </Routes>,
  );
};
const selected = () =>
  screen
    .queryAllByTestId("session-trace")
    .filter((el) => el.dataset.selected === "true")
    .map((el) => Number(el.dataset.traceIndex) + 1);

beforeEach(() => {
  resetApp();
  setTopicsLiveOverride(false);
});
afterEach(() => {
  cleanup();
  setTopicsLiveOverride(null);
  vi.restoreAllMocks();
  window.history.pushState({}, "", "/");
});

describe("A session by its own address", () => {
  it("is the same screen, with no list to go through", async () => {
    const server = serve({ sessions: { [A]: traceRows(3) } });
    open();
    await showsTurns([1, 2, 3]);
    await waitFor(() => expect(app.comments.counts).toBe(true));
    expect(screen.queryByRole("button", { name: "Next" })).toBeNull();
    expect(server.words()).toEqual(["page 0 of 0"]);
    expect(app.comments).toMatchObject({ projectId: PROJECT, targetId: A });
    fireEvent.click(screen.getByRole("button", { name: "Close (Esc)" }));
    expect(
      screen.getByText(`The list at /dashboard/observe/${PROJECT}/sessions`),
    ).toBeVisible();
  });

  it("opens at the trace that is named in it, on whatever page that is", async () => {
    // The place of the words is found by measuring them.
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
    const server = serve({ sessions: { [A]: traceRows(34) } });
    open(`?trace=${TRACE(32)}&turn=32`);
    await waitFor(() => expect(selected()).toEqual([32]));
    // Its number names the page: those between are not read.
    expect(server.words()).toEqual(["page 0 of 0", "page 3 of 0"]);
  });

  it("finds a trace without its number, page by page", async () => {
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
    const server = serve({ sessions: { [A]: traceRows(34) } });
    open(`?trace=${TRACE(15)}`);
    await waitFor(() => expect(selected()).toEqual([15]));
    expect(server.words()).toEqual(["page 0 of 0", "page 1 of 0"]);
  });

  it("is not left by one Escape too many", async () => {
    serve({ sessions: { [A]: traceRows(3) } });
    open();
    await showsTurns([1, 2, 3]);
    fireEvent.keyDown(document.activeElement, { key: "Escape" });
    expect(screen.getByTestId("session-screen")).toBeVisible();
  });

  it("says when the session is not in this workspace", async () => {
    const server = serve({ sessions: { [A]: [] } });
    open("", SESSION(7));
    expect(await screen.findByTestId("session-missing")).toHaveTextContent(
      "It isn't in Support, the one that is open, or it was deleted.",
    );
    await nearEnd();
    expect(server.asked).toHaveLength(1);
  });
});
