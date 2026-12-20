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

  it("formats newly added framework identifiers into human-readable labels", () => {
    expect(frameworkLabel({ name: "anthropic_sdk" })).toBe("Anthropic SDK");
    expect(frameworkLabel({ name: "autogen" })).toBe("AutoGen");
    expect(frameworkLabel({ name: "llamaindex" })).toBe("LlamaIndex");
    expect(frameworkLabel({ name: "vercel_ai" })).toBe("Vercel AI SDK");
    expect(frameworkLabel({ name: "mastra" })).toBe("Mastra");
  });

  it("formats LangGraph and LangChain as .js for JS/TS entries while preserving version and Python labels", () => {
    expect(frameworkLabel({ name: "langgraph" }, "src/main.ts")).toBe(
      "LangGraph.js",
    );
    expect(frameworkLabel({ name: "langchain" }, "src/main.js")).toBe(
      "LangChain.js",
    );
    expect(
      frameworkLabel({ name: "langgraph", version: "0.2.5" }, "SRC/MAIN.TSX"),
    ).toBe("LangGraph.js 0.2.5");
    expect(frameworkLabel({ name: "langchain" }, "agent.mjs")).toBe(
      "LangChain.js",
    );
    expect(frameworkLabel({ name: "langgraph" }, "main.py")).toBe("LangGraph");
    expect(frameworkLabel({ name: "langgraph" })).toBe("LangGraph");
    expect(frameworkLabel({ name: "openai_agents" }, "src/main.ts")).toBe(
      "OpenAI Agents SDK",
    );
    expect(frameworkLabel({ name: "unknown" }, "src/main.ts")).toBe(
      "Couldn't tell the framework",
    );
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
