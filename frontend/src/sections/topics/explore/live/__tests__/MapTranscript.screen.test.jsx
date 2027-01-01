import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  app,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsTurns,
  TRACE,
  traceRows,
} from "src/sections/projects/TracesDrawer/__tests__/session.fixture";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { long } from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import { serveTopic, TOPIC } from "../../../conversation/__tests__/topicServer";
import MapBack from "../MapBack";
import MapTranscript from "../MapTranscript";

const copied = vi.hoisted(() => vi.fn());
vi.mock("src/utils/utils", async (original) => ({
  ...(await original()),
  copyToClipboard: copied,
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("src/sections/topics/explore/observe/useTopicsReadable", () => ({
  useTopicsReadable: () => ({ readable: true, asking: false, unit: app.unit }),
}));

// A dot of the map in the real session screen, over a small server.

const A = SESSION(1);
const reading = (id) =>
  long(3, 2, {
    unit_id: id,
    topic: { id: TOPIC, name: "Refund status", lens: "want" },
    exchanges: [1, 2, 3].map((turn) => ({
      turn,
      started_at: `2026-12-01T10:00:0${turn}Z`,
      latency_ms: 500,
      trace_id: TRACE(turn),
      trace_url: null,
    })),
  });

let server;
const mount = (props = {}, one = "session") =>
  render(
    <MapTranscript
      projectId={PROJECT}
      lens="want"
      point={{ id: A }}
      group={{ topic: { name: "Refunds" } }}
      meta={{ unit_label: { one } }}
      onClose={vi.fn()}
      {...props}
    />,
  );
const box = () => screen.getByTestId("session-screen");
const wide = Object.getOwnPropertyDescriptor(Element.prototype, "clientWidth");

beforeEach(() => {
  resetApp();
  copied.mockClear();
  app.unit = "sessions";
  server = serve({ sessions: { [A]: traceRows(3) } });
  serveTopic({ [A]: reading(A), [TRACE(1)]: reading(TRACE(1)) });
  Object.defineProperty(Element.prototype, "clientWidth", {
    configurable: true,
    get: () => 480,
  });
});
afterEach(() => {
  Object.defineProperty(Element.prototype, "clientWidth", wide);
});

describe("a dot read over the map", () => {
  it("opens in one column at its beginning, with what broke and no next one", async () => {
    mount();
    await showsTurns([1, 2, 3]);
    expect(box()).not.toHaveAttribute("data-wide");
    expect(within(box()).queryByRole("button", { name: "Next" })).toBeNull();
    // The claim is one line under the bar: the words are first.
    expect(
      await within(box()).findByText("Refund claimed too early"),
    ).toBeVisible();
    expect(server.words()).toEqual(["page 0 of 0"]);
  });

  it("leads to the page of its topic, once that is known", async () => {
    const onOpenTopic = vi.fn();
    mount({ onOpenTopic });
    await showsTurns([1, 2, 3]);
    await within(box()).findByText("Refund claimed too early");
    fireEvent.click(within(box()).getByRole("button", { name: "More" }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Open Refund status" }),
    );
    expect(onOpenTopic).toHaveBeenCalledWith(
      expect.objectContaining({ id: TOPIC }),
      A,
    );
  });

  // The map has a step of its own in the history for the dot (MapBack), and
  // the screen adds no second one.
  describe("Back", () => {
    const Page = () => {
      const [id, setId] = useState(null);
      const close = () => setId(null);
      return (
        <>
          <button type="button" onClick={() => setId(A)}>
            A dot
          </button>
          <MapBack map="card" id={id} onOpen={setId} onClose={close} />
          {id && (
            <MapTranscript
              projectId={PROJECT}
              lens="want"
              point={{ id }}
              group={{ topic: { name: "Refunds" } }}
              meta={{ unit_label: { one: "session" } }}
              onClose={close}
            />
          )}
        </>
      );
    };
    const back = () =>
      act(
        () =>
          new Promise((resolve) => {
            window.addEventListener("popstate", resolve, { once: true });
            window.history.back();
          }),
      );
    const isOpen = () => screen.queryByTestId("session-screen") !== null;
    const openIt = async () => {
      window.history.pushState({}, "", "/before");
      window.history.pushState({}, "", "/map");
      render(<Page />);
      fireEvent.click(screen.getByRole("button", { name: "A dot" }));
      await showsTurns([1, 2, 3]);
    };
    afterEach(() => window.history.pushState({}, "", "/"));

    it("leaves the map once the session was closed by its button", async () => {
      await openIt();
      fireEvent.click(
        within(box()).getByRole("button", { name: "Close (Esc)" }),
      );
      await waitFor(() =>
        expect(window.history.state?.usr?.dot).toBeUndefined(),
      );
      // The map follows the browser's own steps a moment later.
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
      expect(isOpen()).toBe(false);
      expect(window.location.pathname).toBe("/map");
      await back();
      expect(window.location.pathname).toBe("/before");
    });

    it("closes the session and stays on the map", async () => {
      await openIt();
      await back();
      expect(isOpen()).toBe(false);
      expect(window.location.pathname).toBe("/map");
      await back();
      expect(window.location.pathname).toBe("/before");
    });
  });

  it("reads a run by its one answer, and its link is the trace's", async () => {
    app.unit = "runs";
    mount({ point: { id: TRACE(1) } }, "run");
    await waitFor(() =>
      expect(within(box()).getByText(/^Question 1 about/)).toBeVisible(),
    );
    expect(server.words()).toEqual([]);
    fireEvent.click(within(box()).getByRole("button", { name: "More" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Copy link" }));
    expect(copied).toHaveBeenLastCalledWith(
      `${window.location.origin}/dashboard/observe/${PROJECT}/trace/${TRACE(1)}`,
    );
  });
});
