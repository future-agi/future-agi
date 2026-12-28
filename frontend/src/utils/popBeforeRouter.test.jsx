/* eslint-disable react/prop-types */
import React from "react";
import { BrowserRouter, Link, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

// jsdom calls capturing listeners first, Chrome calls all of them in the order they were
// added. Without the option jsdom does as Chrome. Hoisted, so that it holds for the
// listener that the module adds when it loads.
vi.hoisted(() => {
  const add = window.addEventListener.bind(window);
  window.addEventListener = (type, listener, options) =>
    add(type, listener, type === "popstate" ? false : options);
});

import "./popBeforeRouter";
import {
  useConnectorNavigationGuard,
  useUnsavedNavigationGuard,
} from "src/sections/gateway/connectors/hooks/useConnectorNavigationGuard";
import useMetricNavigationGuard from "src/sections/derived-metrics/use_metric_navigation_guard";
import useUnsavedNavigation from "src/sections/skills/editor/useUnsavedNavigation";
import main from "src/main.jsx?raw";

const Asks = ({ leave }) => (
  <div role="dialog">
    <button type="button" onClick={leave}>
      Leave
    </button>
  </div>
);

const EDITORS = {
  "Fallbacks and Auto routing": function Editor() {
    const [dirty, setDirty] = React.useState(true);
    const { open, discard } = useUnsavedNavigationGuard(dirty, () =>
      setDirty(false),
    );
    return open ? <Asks leave={discard} /> : null;
  },
  Connectors: function Editor() {
    const guard = useConnectorNavigationGuard(() => {});
    const { reportKey } = guard;
    React.useEffect(() => reportKey(true), [reportKey]);
    return guard.reviewKind ? <Asks leave={guard.discard} /> : null;
  },
  "the metric editor": function Editor() {
    const [go, setGo] = React.useState(null);
    useMetricNavigationGuard(true, (next) => setGo(() => next));
    return go ? <Asks leave={go} /> : null;
  },
  "the skill editor": function Editor() {
    const { blocked, proceed } = useUnsavedNavigation(true);
    return blocked ? <Asks leave={proceed} /> : null;
  },
};

describe.each(Object.entries(EDITORS))(
  "Back with unsaved changes in %s",
  (_, Editor) => {
    beforeEach(() => {
      window.history.replaceState(null, "", "/list");
    });

    it("asks first, keeps the page, and leaves only on Leave", async () => {
      render(
        <BrowserRouter>
          <Routes>
            <Route path="/list" element={<Link to="/edit">Edit</Link>} />
            <Route
              path="/edit"
              element={
                <>
                  <p>the editor</p>
                  <Editor />
                </>
              }
            />
          </Routes>
        </BrowserRouter>,
      );
      fireEvent.click(screen.getByText("Edit"));
      expect(screen.getByText("the editor")).toBeInTheDocument();

      act(() => window.history.back());
      expect(await screen.findByRole("dialog")).toBeInTheDocument();
      expect(screen.getByText("the editor")).toBeInTheDocument();
      await waitFor(() => expect(window.location.pathname).toBe("/edit"));

      fireEvent.click(screen.getByText("Leave"));
      expect(await screen.findByText("Edit")).toBeInTheDocument();
      expect(window.location.pathname).toBe("/list");
    });
  },
);

it("is loaded by main.jsx, which starts the router", () => {
  expect(main).toMatch(/^import "\.\/utils\/popBeforeRouter";$/m);
});
