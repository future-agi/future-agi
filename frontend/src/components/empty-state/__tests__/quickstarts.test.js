import { describe, it, expect } from "vitest";
import {
  quickstartDataset,
  quickstartPrompt,
  quickstartTracing,
} from "../quickstarts";

// What useSdkUrls() returns on a self-hosted install.
const SELF_HOSTED = {
  apiUrl: "https://fi.acme.test",
  tracesUrl: "https://otlp.acme.test",
};

const codeOf = (quickstart) => quickstart.snippets[0].code;

describe("quickstarts", () => {
  it("points the tracing quickstart at the install's API and collector via Python os.environ", () => {
    const code = codeOf(quickstartTracing("my-project", SELF_HOSTED));
    expect(code).toContain('fi-instrumentation-otel>=1.5.0');
    expect(code).toContain('os.environ["FI_BASE_URL"] = "https://fi.acme.test"');
    expect(code).toContain(
      'os.environ["FI_TRACES_URL"] = "https://otlp.acme.test"',
    );
    expect(code).toContain('project_name="my-project"');
    // Both env assignments must happen before importing the SDK and before register().
    const sdkImportAt = code.indexOf("from fi_instrumentation import");
    expect(code.indexOf('os.environ["FI_BASE_URL"]')).toBeLessThan(sdkImportAt);
    expect(code.indexOf('os.environ["FI_TRACES_URL"]')).toBeLessThan(
      sdkImportAt,
    );
    expect(sdkImportAt).toBeLessThan(code.indexOf("register("));
  });

  it("prompts for the trace collector when a self-hosted install omits tracesUrl", () => {
    const code = codeOf(
      quickstartTracing("my-project", {
        apiUrl: "https://fi.acme.test",
        tracesUrl: "",
      }),
    );
    expect(code).toContain('os.environ["FI_BASE_URL"] = "https://fi.acme.test"');
    expect(code).not.toMatch(/^os\.environ\["FI_TRACES_URL"\]/m);
    expect(code).toContain('Set os.environ["FI_TRACES_URL"]');
  });

  it.each([
    ["dataset", quickstartDataset],
    ["prompt", quickstartPrompt],
  ])(
    "names the install's API in the %s quickstart, and no collector",
    (_, build) => {
      const code = codeOf(build(SELF_HOSTED));
      expect(code).toContain(
        'os.environ["FI_BASE_URL"] = "https://fi.acme.test"',
      );
      expect(code).not.toContain("FI_TRACES_URL");
    },
  );

  it.each([
    ["tracing", () => quickstartTracing("my-project")],
    ["dataset", () => quickstartDataset()],
    ["prompt", () => quickstartPrompt()],
  ])(
    "leaves the SDK default alone on Cloud or before the server answers (%s)",
    (_, build) => {
      const code = codeOf(build());
      expect(code).toContain('os.environ["FI_API_KEY"] = "your-api-key"');
      expect(code).not.toMatch(/^os\.environ\["FI_BASE_URL"\]/m);
      expect(code).not.toMatch(/^os\.environ\["FI_TRACES_URL"\]/m);
      expect(code).not.toMatch(/futureagi\.com/);
    },
  );
});
