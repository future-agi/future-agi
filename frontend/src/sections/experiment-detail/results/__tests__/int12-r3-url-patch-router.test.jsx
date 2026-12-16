/* eslint-disable react/prop-types */
// Step 24 proof: the compare page's URL writes keep the rest of its query
// under any router. Replacing a left-out `cand=` must not drop `runs=` and
// `baseline=`, or the page falls back to "Pick runs to compare".
import React, { useEffect } from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import useResultsUrlState from "../useResultsUrlState";

function Probe({ writes }) {
  const { patch, runIds, baseline } = useResultsUrlState();
  const location = useLocation();
  useEffect(() => {
    writes.forEach((w) => patch(w));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <div>
      <span data-testid="search">{location.search}</span>
      <span data-testid="runs">{runIds.join(",")}</span>
      <span data-testid="baseline">{baseline ?? ""}</span>
    </div>
  );
}

function mount(writes, query = "?runs=a,b,c&baseline=b&cand=c") {
  return render(
    <MemoryRouter
      initialEntries={[`/dashboard/develop/d1/compare/summary${query}`]}
    >
      <Routes>
        <Route
          path="/dashboard/develop/:dataset/compare/:tab"
          element={<Probe writes={writes} />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

afterEach(cleanup);

describe("compare page URL writes under an in-memory router", () => {
  it("keeps the runs and baseline when the candidate is replaced", () => {
    mount([{ cand: "a" }]);
    const params = new URLSearchParams(
      screen.getByTestId("search").textContent,
    );
    expect(params.get("runs")).toBe("a,b,c");
    expect(params.get("baseline")).toBe("b");
    expect(params.get("cand")).toBe("a");
    expect(screen.getByTestId("runs")).toHaveTextContent("a,b,c");
  });

  it("composes two writes made in the same tick", () => {
    mount([{ cand: "a" }, { show: "changed" }]);
    const params = new URLSearchParams(
      screen.getByTestId("search").textContent,
    );
    expect(params.get("runs")).toBe("a,b,c");
    expect(params.get("cand")).toBe("a");
    expect(params.get("show")).toBe("changed");
    expect(screen.getByTestId("baseline")).toHaveTextContent("b");
  });
});
