import React from "react";
import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useLoadedSavedView } from "../useLoadedSavedView";

const registerGetViewRevision = vi.fn();

vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => ({ registerGetViewRevision }),
}));

function Harness({ activeViewTabId, savedViews, liveRevision, onState }) {
  const state = useLoadedSavedView(activeViewTabId, savedViews, {
    liveRevision,
  });
  onState(state);
  return null;
}

describe("useLoadedSavedView", () => {
  it("pins the loaded revision across background saved-views list refetches", () => {
    registerGetViewRevision.mockClear();
    let latest;
    const v1 = { id: "v-1", name: "S1", revision: 1, config: { filters: [] } };
    const v2 = {
      id: "v-1",
      name: "S1",
      revision: 2,
      config: { filters: [{ field: "status" }] },
    };

    const { rerender } = render(
      <Harness
        activeViewTabId="v-1"
        savedViews={{ custom_views: [v1] }}
        onState={(s) => {
          latest = s;
        }}
      />,
    );
    expect(latest.loadedViewRef.current?.revision).toBe(1);

    // Background refetch brings revision 2; editor keeps revision 1 pinned.
    rerender(
      <Harness
        activeViewTabId="v-1"
        savedViews={{ custom_views: [v2] }}
        onState={(s) => {
          latest = s;
        }}
      />,
    );
    expect(latest.loadedViewRef.current?.revision).toBe(1);

    // Registered revision getter returns the pinned revision.
    const getter = registerGetViewRevision.mock.calls.find(
      ([fn]) => typeof fn === "function",
    )?.[0];
    expect(getter?.()).toBe(1);

    // Switching to another view pins the new view's revision.
    const other = { id: "v-2", name: "S2", revision: 4, config: {} };
    rerender(
      <Harness
        activeViewTabId="v-2"
        savedViews={{ custom_views: [v2, other] }}
        onState={(s) => {
          latest = s;
        }}
      />,
    );
    expect(latest.loadedViewRef.current?.revision).toBe(4);
  });
});
