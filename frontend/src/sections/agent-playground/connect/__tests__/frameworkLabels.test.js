import { describe, expect, it } from "vitest";
import { connectorLabel, frameworkLabel } from "../frameworkLabels";

describe("frameworkLabel", () => {
  it("says plainly when there is no framework or it couldn't be told", () => {
    expect(frameworkLabel({ name: "none" })).toBe("No agent framework");
    expect(frameworkLabel({ name: "unknown" })).toBe(
      "Couldn't tell the framework",
    );
    expect(frameworkLabel(null)).toBe("Couldn't tell the framework");
  });
});

describe("connectorLabel", () => {
  it("names known connectors and humanizes the rest", () => {
    expect(connectorLabel("livekit")).toBe("LiveKit");
    expect(connectorLabel("retell_chat")).toBe("Retell chat");
    expect(connectorLabel("langgraph")).toBe("LangGraph");
    expect(connectorLabel("brand_new_one")).toBe("Brand new one");
  });
});
