import { describe, expect, it } from "vitest";

import { shortReference } from "./sessionStatus";

// A session made by ingestion carries its id as its name
// (agentcc/services/log_ingestion.py, _ensure_sessions_exist).
const auto = (id) => ({ session_id: id, name: id });

describe("shortReference", () => {
  it("shows the two ends of a long id", () => {
    expect(shortReference(auto("0b8aba47-6204-567a-9168-4785323824d3"))).toBe(
      "0b8aba47…3824d3",
    );
    expect(shortReference(auto("clk-gateway-session-9"))).not.toBe(
      shortReference(auto("clk-gateway-session-10")),
    );
  });

  it("shows the end of a short id", () => {
    expect(shortReference(auto("conv-012"))).toBe("…nv-012");
    expect(shortReference(auto("7"))).toBe("…7");
    expect(shortReference({ session_id: "conv-012", name: "" })).toBe(
      "…nv-012",
    );
  });

  it("says nothing for a named session or one without an id", () => {
    expect(
      shortReference({ session_id: "conv-012", name: "Refund flow" }),
    ).toBe("");
    expect(shortReference({ session_id: "", name: "" })).toBe("");
    expect(shortReference(null)).toBe("");
  });
});
