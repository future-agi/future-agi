import { describe, expect, it } from "vitest";
import {
  AUTO_TRACER_LANGUAGES,
  autoTracerSnippets,
} from "../traceAiCatalog";

describe("autoTracerSnippets", () => {
  it("python starts the entry file through fi-instrument", () => {
    const a = autoTracerSnippets({
      language: "python",
      project: "loyalty-points-desk-2",
      entry: "app/main.py:agent",
    });
    expect(a.start).toBe("fi-instrument python app/main.py");
    expect(a.install).toMatch(/^pip install fi-instrumentation-otel/);
    expect(a.keys).toContain('FI_PROJECT_NAME="loyalty-points-desk-2"');
  });

  it("node keeps the start command", () => {
    expect(autoTracerSnippets({ language: "node" }).start).toBe(
      'NODE_OPTIONS="--require @traceai/auto/register" npm start',
    );
  });

  it("every listed language has install, keys and start", () => {
    for (const { value } of AUTO_TRACER_LANGUAGES) {
      const a = autoTracerSnippets({ language: value, project: "p" });
      expect(a.install && a.keys && a.start).toBeTruthy();
    }
  });
});
