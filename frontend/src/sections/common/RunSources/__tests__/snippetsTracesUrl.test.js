import { describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { traceUploadScript } from "../snippets/python";

// Where run_and_upload.py sends spans. The Python SDK posts them to
// <base>/tracer/v1/traces, and on a self-hosted install that route is served
// by the trace collector (OTLP/HTTP, http://localhost:4318 on Standalone),
// not by the API in FI_BASE_URL.
const IDS = { datasetId: "d1", datasetName: "Set", runLabel: "#1" };
const script = (ids) =>
  traceUploadScript({ entry: catalogEntry("custom_python"), ids });
const SKIP =
  "Skipping span export: to export spans, set FI_TRACES_URL to your trace collector's URL (http://localhost:4318 on a local install).";

describe("run_and_upload.py · trace collector address", () => {
  it("bakes in the install's collector URL as the FI_TRACES_URL default when it is known", () => {
    const file = script({ ...IDS, collectorUrl: "http://localhost:4318" });
    expect(file).toContain(
      'TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip() or "http://localhost:4318"',
    );
    expect(file).toContain("    traces_url = TRACES_URL");
  });

  it("reads FI_TRACES_URL alone when the install's collector URL is not known", () => {
    const file = script(IDS);
    expect(file).toContain(
      'TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip()  # trace collector',
    );
  });

  it.each([
    ["a placeholder", "YOUR_FI_COLLECTOR_URL"],
    ["the traces placeholder", "YOUR_FI_TRACES_URL"],
    ["a non-http address", "ftp://collector:4318"],
    ["text with a quote", 'http://x" + y'],
  ])("does not bake in %s as the collector URL", (_label, collectorUrl) => {
    const file = script({ ...IDS, collectorUrl });
    expect(file).toContain(
      'TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip()  # trace collector',
    );
    expect(file).not.toContain(collectorUrl);
  });

  it("prints exactly one plain skip line that says how to turn span export on", () => {
    // the line is split over two string literals to stay within 88 columns
    const file = script(IDS).replace(/"\n\s+"/g, "");
    expect(file.split(SKIP)).toHaveLength(2);
    expect(file).not.toContain(
      "set FI_TRACES_URL to your trace collector address.",
    );
  });
});
