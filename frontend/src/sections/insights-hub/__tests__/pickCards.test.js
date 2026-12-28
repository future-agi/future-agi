import { describe, expect, it } from "vitest";
import { pickOrder, pickTip } from "../pickCards";

describe("the pick page's cards", () => {
  it("are tipped with the tab and project they open, and what it is", () => {
    const support = { id: "s", name: "support-agent", kind: "chat" };
    expect(pickTip(support, "ask")).toBe("Open Ask for support-agent · Chat");
    expect(pickTip({ ...support, description: "Retail chat" }, "reports")).toBe(
      "Open Insights for support-agent · Retail chat",
    );
  });

  it("run largest first, by this week's count, else the 30-day traces", () => {
    const voice = { id: "v", name: "voice-concierge", last_30_days_vol: 0 };
    const coding = { id: "c", name: "coding-agent", last_30_days_vol: 10 };
    const support = { id: "s", name: "support-agent", last_30_days_vol: 5 };
    const headlines = new Map([
      ["s", { total: { count: 184230 } }],
      ["c", { total: { count: 6124 } }],
      ["v", { total: { count: 2267 } }],
    ]);
    const names = (list) => list.map((project) => project.name);
    expect(names(pickOrder([voice, coding, support], headlines))).toEqual([
      "support-agent",
      "coding-agent",
      "voice-concierge",
    ]);
    // Before the week's counts arrive: the 30-day traces, ties in order.
    expect(names(pickOrder([voice, support, coding]))).toEqual([
      "coding-agent",
      "support-agent",
      "voice-concierge",
    ]);
  });
});
