import { describe, it, expect } from "vitest";

import { SDK_URLS_UNAVAILABLE_NOTE, quickstartTracing } from "../quickstarts";

const SELF_HOSTED = {
  apiUrl: "http://localhost:8001",
  tracesUrl: "http://localhost:4319",
};

const pythonCode = (sdkUrls) =>
  quickstartTracing("my-project", sdkUrls).snippets[0].code;

describe("the Observe empty-state quickstart", () => {
  it("points a self-hosted SDK at the install's API and collector", () => {
    const code = pythonCode(SELF_HOSTED);

    expect(code).toContain('export FI_BASE_URL="http://localhost:8001"');
    expect(code).toContain('export FI_TRACES_URL="http://localhost:4319"');
    expect(code).toContain('pip install -U "fi-instrumentation-otel>=1.5.0"');
    expect(code).toContain('project_name="my-project"');
  });

  it.each([
    ["on Future AGI Cloud", { apiUrl: null, tracesUrl: null }],
    ["when no URLs are given", undefined],
    ["when the URLs are null", null],
  ])("keeps the SDK defaults %s", (_, sdkUrls) => {
    const code = pythonCode(sdkUrls);

    expect(code).not.toContain("FI_BASE_URL");
    expect(code).not.toContain("FI_TRACES_URL");
    expect(code).toContain('export FI_API_KEY="your-api-key"');
    expect(code).toContain('export FI_SECRET_KEY="your-secret-key"');
    expect(code).not.toContain("Self-hosted");
  });

  it("says to set both URLs when they could not be fetched", () => {
    const code = pythonCode({ isError: true, apiUrl: null, tracesUrl: null });

    expect(code).toContain(SDK_URLS_UNAVAILABLE_NOTE);
    expect(code).toContain("FI_BASE_URL (this install's API URL)");
    expect(code).toContain("FI_TRACES_URL (its trace collector URL)");
    expect(code).not.toContain("export FI_BASE_URL=");
    expect(code).toContain('export FI_API_KEY="your-api-key"');
  });
});
