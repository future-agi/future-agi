/* eslint-disable react/prop-types */
// L3: the dataset Experiments tab body and header DevelopDetailView mounts.
// Prototype -> the runs view (DSX leaderboard). Every other build -> the
// experiments list with an entry to the runs view, which has a way back and
// is remembered for the person; with VITE_EXPERIMENTS_NEW_PAGES explicitly
// false, the list alone.
// The gate that reads the build runs here with the values of a real build:
// in the test mode it answers as the prototype does, which once hid that the
// shipped web app never offered the runs view.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import {
  experimentsBasicFromEnv,
  setLaunchOverrideForTest,
} from "src/launch/launchSwitch";
import { useLayoutStore } from "src/sections/common/ux/oneview/layoutPrefs";

const mode = vi.hoisted(() => ({ prototype: true }));
const mounts = vi.hoisted(() => ({
  dsxTab: 0,
  dsxHeader: 0,
  tab: 0,
  header: 0,
  refs: [],
}));
const requests = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => mode.prototype,
}));
vi.mock("../../DataTab/dataAccessGate", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    isDevelopEndpointOffered: (endpoint) => typeof endpoint === "function",
    versionedGridWritesOn: () =>
      actual.versionedGridWritesOn({ stagedWorld: mode.prototype }),
  };
});
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: requests,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../ExperimentTab/ExperimentTab", async () => {
  const R = await import("react");
  return {
    default: R.forwardRef((props, ref) => {
      mounts.dsxTab += 1;
      mounts.refs.push(ref);
      return <div data-testid="dsx-leaderboard" />;
    }),
  };
});
vi.mock("../../ExperimentTab/ExperimentTabHeader", () => ({
  default: () => {
    mounts.dsxHeader += 1;
    return <div data-testid="dsx-header" />;
  },
}));
vi.mock("../ExperimentTab", async () => {
  const R = await import("react");
  return {
    default: R.forwardRef((props, ref) => {
      mounts.tab += 1;
      mounts.refs.push(ref);
      return <div data-testid="classic-list">{props.viewEntry}</div>;
    }),
  };
});
vi.mock("../ExperimentTabHeader", () => ({
  default: () => {
    mounts.header += 1;
    return <div data-testid="classic-header" />;
  },
}));

import ExperimentTabSwitch from "../ExperimentTabSwitch";
import ExperimentTabHeaderSwitch from "../ExperimentTabHeaderSwitch";

const OPEN = "Open the runs view";
const BACK = "Back to the experiments list";
const setRowSelected = vi.fn();

let client;
const both = (userId = "u1") => {
  const ref = React.createRef();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <AuthContext.Provider value={{ user: { id: userId }, role: "Owner" }}>
      <QueryClientProvider client={client}>
        <BrowserRouter>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={
                <>
                  <ExperimentTabHeaderSwitch tabRef={ref} rowSelected={[]} />
                  <ExperimentTabSwitch
                    ref={ref}
                    setRowSelected={setRowSelected}
                  />
                </>
              }
            />
          </Routes>
        </BrowserRouter>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return ref;
};
// A new page load: the choice is read from the browser's storage again.
const reload = (userId) => {
  cleanup();
  client?.clear();
  useLayoutStore.setState({ byKey: {} });
  both(userId);
};

beforeEach(() => {
  localStorage.clear();
  useLayoutStore.setState({ byKey: {} });
  setRowSelected.mockReset();
  requests.get.mockReset();
  requests.get.mockResolvedValue({
    data: { count: 0, next: null, results: [] },
  });
  window.history.replaceState(
    null,
    "",
    "/dashboard/develop/d1?tab=experiments",
  );
});
afterEach(() => {
  setLaunchOverrideForTest(null);
  cleanup();
  client?.clear();
  Object.assign(mounts, { dsxTab: 0, dsxHeader: 0, tab: 0, header: 0 });
  mounts.refs = [];
});

describe("L3 Experiments tab switch", () => {
  it("prototype mode keeps the DSX leaderboard and header, with no way to a list", () => {
    mode.prototype = true;
    setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
    const ref = both();
    expect(screen.getByTestId("dsx-leaderboard")).toBeTruthy();
    expect(screen.getByTestId("dsx-header")).toBeTruthy();
    expect(screen.queryByRole("button", { name: BACK })).toBeNull();
    expect(mounts.tab + mounts.header).toBe(0);
    expect(mounts.refs).toContain(ref);
    expect(requests.get).not.toHaveBeenCalled();
  });

  // Explicit OFF gates new surfaces, never the classic list.
  it("non-prototype with an explicit false build input mounts the classic list and header alone", () => {
    mode.prototype = false;
    const experimentsBasic = experimentsBasicFromEnv({
      VITE_EXPERIMENTS_NEW_PAGES: "false",
    });
    expect(experimentsBasic).toBe(false);
    setLaunchOverrideForTest({ launch: true, experimentsBasic });
    both();
    expect(screen.getByTestId("classic-list")).toBeVisible();
    expect(screen.getByTestId("classic-header")).toBeVisible();
    expect(screen.queryByRole("button", { name: OPEN })).toBeNull();
    expect(mounts.dsxTab + mounts.dsxHeader).toBe(0);
  });
});

describe("Experiments tab of the shipped web app", () => {
  beforeEach(() => {
    mode.prototype = false;
    setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  });

  it("starts on the experiments list and opens the runs view beside it", async () => {
    const ref = both();
    expect(screen.getByTestId("classic-list")).toBeVisible();
    expect(screen.getByTestId("classic-header")).toBeVisible();
    expect(mounts.dsxTab + mounts.dsxHeader).toBe(0);
    expect(requests.get).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: OPEN }));
    expect(screen.getByTestId("dsx-header")).toBeVisible();
    expect(screen.getByTestId("dsx-leaderboard")).toBeVisible();
    expect(screen.queryByTestId("classic-list")).toBeNull();
    expect(screen.queryByTestId("classic-header")).toBeNull();
    // Ticked experiments are not ticked runs.
    expect(setRowSelected).toHaveBeenCalledWith([]);
    expect(mounts.refs.at(-1)).toBe(ref);
    // Under the runs it reads the list for the experiments it cannot show.
    await waitFor(() => expect(requests.get).toHaveBeenCalledTimes(1));
    const [url, { params }] = requests.get.mock.calls[0];
    expect(url).toBe("/model-hub/experiments/v2/list/");
    expect(params).toEqual({ dataset_id: "d1", page: 1, limit: 200 });
  });

  it("goes back to the list", () => {
    both();
    fireEvent.click(screen.getByRole("button", { name: OPEN }));
    fireEvent.click(screen.getByRole("button", { name: BACK }));
    expect(screen.getByTestId("classic-list")).toBeVisible();
    expect(screen.getByTestId("classic-header")).toBeVisible();
    expect(screen.queryByTestId("dsx-leaderboard")).toBeNull();
  });

  it("remembers the choice for the person who made it", () => {
    both("u1");
    fireEvent.click(screen.getByRole("button", { name: OPEN }));
    reload("u1");
    expect(screen.getByTestId("dsx-leaderboard")).toBeVisible();
    reload("u2");
    expect(screen.getByTestId("classic-list")).toBeVisible();

    reload("u1");
    fireEvent.click(screen.getByRole("button", { name: BACK }));
    reload("u1");
    expect(screen.getByTestId("classic-list")).toBeVisible();
  });

  it("takes the runs view's own search, filters and version out of the address on the way back", () => {
    window.history.replaceState(
      null,
      "",
      "/dashboard/develop/d1?tab=experiments&version=3",
    );
    both();
    fireEvent.click(screen.getByRole("button", { name: OPEN }));
    // As the runs view writes them while it is open.
    window.history.replaceState(
      null,
      "",
      "/dashboard/develop/d1?tab=experiments&version=3&q=bot&filters=%5B1%5D",
    );
    fireEvent.click(screen.getByRole("button", { name: BACK }));
    expect(window.location.search).toBe("?tab=experiments&version=3");
  });
});
