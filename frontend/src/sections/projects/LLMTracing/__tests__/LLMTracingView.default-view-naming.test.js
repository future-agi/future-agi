import { describe, expect, it } from "vitest";

import {
  DEFAULT_VIEW_NAME,
  defaultViewNameFor,
  findOwnDefaultView,
  tabTypeForSelectedTab,
} from "src/api/project/saved-views";

describe("Observe tracing default view resolution", () => {
  it("uses distinct per-tab default names so traces and spans defaults never collide", () => {
    const tracesTab = tabTypeForSelectedTab("trace");
    const spansTab = tabTypeForSelectedTab("spans");
    expect(defaultViewNameFor(tracesTab)).toBe(DEFAULT_VIEW_NAME);
    expect(defaultViewNameFor(spansTab)).toBe("Default spans view");
    expect(defaultViewNameFor(spansTab)).not.toBe(defaultViewNameFor(tracesTab));
  });

  it("finds only the caller's own default for the active tab_type", () => {
    const views = [
      {
        id: "v-traces-own",
        name: DEFAULT_VIEW_NAME,
        tab_type: "traces",
        created_by: { id: "user-1" },
      },
      {
        id: "v-spans-teammate",
        name: "Default spans view",
        tab_type: "spans",
        created_by: { id: "user-2" },
      },
      {
        id: "v-spans-own",
        name: "Default spans view",
        tab_type: "spans",
        created_by: { id: "user-1" },
      },
    ];

    expect(
      findOwnDefaultView(views, { tabType: "traces", userId: "user-1" })?.id,
    ).toBe("v-traces-own");
    expect(
      findOwnDefaultView(views, { tabType: "spans", userId: "user-1" })?.id,
    ).toBe("v-spans-own");
    expect(
      findOwnDefaultView(views, { tabType: "spans", userId: "user-3" }),
    ).toBeNull();
  });
});
