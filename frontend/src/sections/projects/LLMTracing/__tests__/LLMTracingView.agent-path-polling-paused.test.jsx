import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const currentDir = path.dirname(fileURLToPath(import.meta.url));

describe("LLMTracingView AgentPath pollingPaused wiring", () => {
  const source = readFileSync(
    path.resolve(currentDir, "../LLMTracingView.jsx"),
    "utf8",
  );

  it("passes primary and compare pollingPaused props from useAgentGraph to AgentPath", () => {
    expect(source).toContain("pollingPaused: isAgentGraphPollingPaused");
    expect(source).toContain("pollingPaused: isCompareAgentPathPollingPaused");
    expect(source).toMatch(
      /<AgentPath[\s\S]*?data=\{agentGraphData\}[\s\S]*?pollingPaused=\{isAgentGraphPollingPaused\}/,
    );
    expect(source).toMatch(
      /<AgentPath[\s\S]*?data=\{compareAgentPathData\}[\s\S]*?pollingPaused=\{isCompareAgentPathPollingPaused\}/,
    );
  });
});
