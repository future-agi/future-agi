import { describe, expect, it } from "vitest";

import { quickstartTracing } from "./quickstarts";

describe("quickstartTracing", () => {
  it("produces runnable Python with a first span and shutdown", () => {
    const { title, snippets, waiting } = quickstartTracing("my-project");
    expect(title).toBe("Send your first trace");
    expect(waiting).toBe("Waiting for the first trace…");
    expect(snippets).toHaveLength(1);
    expect(snippets[0].label).toBe("Python");

    const code = snippets[0].code;
    expect(code).toContain("# pip install fi-instrumentation-otel");
    expect(code).toContain('os.environ["FI_API_KEY"] = "your-api-key"');
    expect(code).toContain('os.environ["FI_SECRET_KEY"] = "your-secret-key"');
    expect(code).toContain('project_name="my-project",');
    expect(code).toContain("tracer_provider.shutdown()");

    const registerAt = code.indexOf("tracer_provider = register(");
    const spanAt = code.indexOf('tracer.start_as_current_span("my-first-span")');
    const shutdownAt = code.indexOf("tracer_provider.shutdown()");
    expect(registerAt).toBeGreaterThan(-1);
    expect(spanAt).toBeGreaterThan(registerAt);
    expect(shutdownAt).toBeGreaterThan(spanAt);
  });

  it("puts the given project name into register", () => {
    const code = quickstartTracing("checkout-agent").snippets[0].code;
    expect(code).toContain('project_name="checkout-agent",');
    expect(code).not.toContain('project_name="my-project"');
  });

  it("emits FI_BASE_URL and FI_TRACES_URL before SDK import when self-hosted sdkUrls are supplied", () => {
    const code = quickstartTracing("checkout-agent", {
      apiUrl: "https://selfhost.example.test",
      tracesUrl: "https://otlp.example.test",
    }).snippets[0].code;
    expect(code).toContain('fi-instrumentation-otel>=1.5.0');
    expect(code).toContain(
      'os.environ["FI_BASE_URL"] = "https://selfhost.example.test"',
    );
    expect(code).toContain(
      'os.environ["FI_TRACES_URL"] = "https://otlp.example.test"',
    );
    const importAt = code.indexOf("from fi_instrumentation import");
    expect(code.indexOf('os.environ["FI_BASE_URL"]')).toBeLessThan(importAt);
    expect(code.indexOf('os.environ["FI_TRACES_URL"]')).toBeLessThan(importAt);
  });

  it("emits FI_BASE_URL without setting FI_TRACES_URL when tracesUrl is empty", () => {
    const code = quickstartTracing("checkout-agent", {
      apiUrl: "https://selfhost.example.test",
      tracesUrl: "",
    }).snippets[0].code;
    expect(code).toContain(
      'os.environ["FI_BASE_URL"] = "https://selfhost.example.test"',
    );
    expect(code).not.toMatch(/^os\.environ\["FI_TRACES_URL"\]/m);
  });
});
