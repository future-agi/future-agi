import { describe, expect, it } from "vitest";

import { quickstartTracing } from "./quickstarts";

const EXPECTED_TRACING_SNIPPET = [
  "# pip install fi-instrumentation-otel",
  "# Save this as quickstart.py, then run: python quickstart.py",
  "import os",
  "",
  "# Replace with your API key and secret key",
  'os.environ["FI_API_KEY"] = "your-api-key"',
  'os.environ["FI_SECRET_KEY"] = "your-secret-key"',
  '# Self-hosted? Also set os.environ["FI_BASE_URL"] to your Future AGI API address (for example "http://localhost:8000") and os.environ["FI_TRACES_URL"] to your trace collector (for example "http://localhost:4318"), or traces and both keys go to Future AGI cloud',
  "",
  "from fi_instrumentation import FITracer, register",
  "from fi_instrumentation.fi_types import ProjectType",
  "",
  "tracer_provider = register(",
  "    project_type=ProjectType.OBSERVE,",
  '    project_name="my-project",',
  ")",
  "tracer = FITracer(tracer_provider.get_tracer(__name__))",
  "",
  "try:",
  '    with tracer.start_as_current_span("my-first-span") as span:',
  "        # Replace this with your app's work",
  '        span.set_attribute("greeting", "hello")',
  "finally:",
  "    tracer_provider.shutdown()  # Sends the span before the script exits",
  "",
  "# Reload this page to see the trace under my-project.",
].join("\n");

describe("quickstartTracing", () => {
  it("matches the full first-trace snippet text", () => {
    const { title, snippets, waiting } = quickstartTracing("my-project");
    expect(title).toBe("Send your first trace");
    expect(waiting).toBe("Waiting for the first trace…");
    expect(snippets).toHaveLength(1);
    expect(snippets[0].label).toBe("Python");
    expect(snippets[0].code).toBe(EXPECTED_TRACING_SNIPPET);
  });

  it("installs only fi-instrumentation-otel and avoids unused openai imports", () => {
    const code = quickstartTracing().snippets[0].code;
    const [installLine] = code.split("\n");
    expect(installLine).toContain("fi-instrumentation-otel");
    expect(code).not.toContain("from openai import");
    expect(code).not.toContain("traceai_openai");
  });

  it("registers a tracer provider, emits a span, and flushes on exit", () => {
    const code = quickstartTracing().snippets[0].code;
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

  it("emits FI_BASE_URL without FI_TRACES_URL when tracesUrl is empty", () => {
    const code = quickstartTracing("checkout-agent", {
      apiUrl: "https://dev.api.futureagi.com",
      tracesUrl: "",
    }).snippets[0].code;
    expect(code).toContain(
      'export FI_BASE_URL="https://dev.api.futureagi.com"',
    );
    expect(code).not.toContain("FI_TRACES_URL");
  });
});
