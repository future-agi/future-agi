import { useLayoutEffect } from "react";
import { act, render, screen } from "@testing-library/react";
import {
  BrowserRouter,
  Link,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { beforeEach, describe, expect, it } from "vitest";

import { useSearchParams } from "../use-search-params";

const DEFAULTS = { tab: "first" };

function Page() {
  const [params, setParams] = useSearchParams(DEFAULTS);
  return (
    <button type="button" onClick={() => setParams({ tab: "second" })}>
      {`tab ${params.tab}`}
    </button>
  );
}

// Opens another page right after this one appeared, before React runs the
// effects it keeps for later: one quick click in the sidebar. Only one, so a
// person who is brought back stays there and the test sees it.
function QuickClick({ onceIn }) {
  const navigate = useNavigate();
  useLayoutEffect(() => {
    if (onceIn.clicked) return;
    onceIn.clicked = true;
    navigate("/other");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return null;
}

function Address() {
  const { pathname, search } = useLocation();
  return <output>{`${pathname}${search}`}</output>;
}

// The same router as the app, in the same mode.
const open = (url, page = <Page />) => {
  window.history.replaceState(null, "", url);
  render(
    <BrowserRouter useTransitions={false}>
      <Address />
      <Routes>
        <Route path="/" element={<Link to="/start">Start</Link>} />
        <Route path="/start" element={page} />
        <Route path="/other" element={<p>Other page</p>} />
      </Routes>
    </BrowserRouter>,
  );
};

// What the address bar shows and what the router believes, which must agree.
const expectAddress = (address) => {
  expect(window.location.pathname + window.location.search).toBe(address);
  expect(screen.getByRole("status").textContent).toBe(address);
};

describe("useSearchParams (routes/hooks)", () => {
  beforeEach(() => window.history.replaceState(null, "", "/"));

  it("does not bring back a person who opened another page at once", () => {
    open(
      "/",
      <>
        <Page />
        <QuickClick onceIn={{ clicked: false }} />
      </>,
    );
    act(() => screen.getByText("Start").click());
    expectAddress("/other");
    expect(screen.getByText("Other page")).toBeTruthy();
  });

  it("writes the default into a page opened by a link", () => {
    open("/");
    act(() => screen.getByText("Start").click());
    expectAddress("/start?tab=first");
    expect(screen.getByRole("button").textContent).toBe("tab first");
  });

  it("writes the default into a page opened by its address", () => {
    open("/start");
    expectAddress("/start?tab=first");
    expect(screen.getByRole("button").textContent).toBe("tab first");
  });

  it("keeps the parameters the address came with", () => {
    open("/start?tab=second");
    expectAddress("/start?tab=second");
    expect(screen.getByRole("button").textContent).toBe("tab second");
  });

  it("writes a later choice", () => {
    open("/start");
    act(() => screen.getByRole("button").click());
    expectAddress("/start?tab=second");
  });
});
