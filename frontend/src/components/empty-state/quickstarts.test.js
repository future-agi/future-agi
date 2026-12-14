import { describe, expect, it } from "vitest";

import { quickstartTracing } from "./quickstarts";

const EXPECTED_TRACING_SNIPPET = [
  'pip install -U "fi-instrumentation-otel>=1.5.0" traceai-openai openai',
  'export FI_API_KEY="your-api-key"',
  'export FI_SECRET_KEY="your-secret-key"',
  'export OPENAI_API_KEY="your-openai-api-key"',
  "",
  "from fi_instrumentation import register",
  "from fi_instrumentation.fi_types import ProjectType",
  "from openai import OpenAI",
  "from traceai_openai import OpenAIInstrumentor",
  "",
  "trace_provider = register(",
  "    project_type=ProjectType.OBSERVE,",
  '    project_name="my-project",',
  ")",
  "OpenAIInstrumentor().instrument(tracer_provider=trace_provider)",
  "",
  "client = OpenAI()",
  "response = client.chat.completions.create(",
  '    model="gpt-4o-mini",',
  '    messages=[{"role": "user", "content": "Say hello in one short sentence."}],',
  ")",
  "print(response.choices[0].message.content)",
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

  it("installs the instrumentor and client packages alongside the SDK", () => {
    const [installLine] = quickstartTracing().snippets[0].code.split("\n");
    expect(installLine).toContain("fi-instrumentation-otel");
    expect(installLine).toContain("traceai-openai");
    expect(installLine.split(" ")).toContain("openai");
  });

  it("instruments the registered provider and makes one model call after register", () => {
    const code = quickstartTracing().snippets[0].code;
    const registerAt = code.indexOf("trace_provider = register(");
    const instrumentAt = code.indexOf(
      "OpenAIInstrumentor().instrument(tracer_provider=trace_provider)",
    );
    const callAt = code.indexOf("client.chat.completions.create(");
    expect(registerAt).toBeGreaterThan(-1);
    expect(instrumentAt).toBeGreaterThan(registerAt);
    expect(callAt).toBeGreaterThan(instrumentAt);
    expect(code.match(/chat\.completions\.create\(/g)).toHaveLength(1);
    expect(code).toContain("OPENAI_API_KEY");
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
