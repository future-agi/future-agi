/*
  Code quickstarts for first-run screens, taken from the docs
  (docs.futureagi.com) and the product's own tracing setup — keep them in step
  with the SDK. Each is { title, snippets: [{ label, code }], waiting? }.

  `sdkUrls` is useSdkUrls(): { apiUrl, tracesUrl } on a self-hosted install,
  else null. The SDKs default to Future AGI Cloud, so off it the keys block
  also names this install's API and, for tracing, its collector.
*/
const KEYS =
  'export FI_API_KEY="your-api-key"\nexport FI_SECRET_KEY="your-secret-key"';

const keysFor = (sdkUrls, { traces = false } = {}) => {
  const lines = [KEYS];
  if (sdkUrls) {
    lines.push(`export FI_BASE_URL="${sdkUrls.apiUrl}"`);
    if (traces && sdkUrls.tracesUrl) {
      lines.push(`export FI_TRACES_URL="${sdkUrls.tracesUrl}"`);
    }
  }
  return lines.join("\n");
};

export const quickstartDataset = (sdkUrls = null) => ({
  title: "Or create it from code",
  snippets: [
    {
      label: "Python",
      code: `pip install futureagi
${keysFor(sdkUrls)}

from fi.datasets import Dataset
from fi.datasets.types import Cell, Column, DataTypeChoices, Row, SourceChoices

dataset = Dataset.get_dataset_config("support-agent-eval")
dataset = dataset.add_columns(columns=[
    Column(name="user_query", data_type=DataTypeChoices.TEXT, source=SourceChoices.OTHERS),
])
dataset = dataset.add_rows(rows=[
    Row(order=1, cells=[Cell(column_name="user_query", value="Where is my order?")]),
])`,
    },
  ],
});

export const QUICKSTART_EVAL = {
  title: "Or run one from code",
  snippets: [
    {
      label: "Python",
      code: `pip install futureagi

from fi.evals import evaluate

result = evaluate("contains", output="Hello world", keyword="Hello")
print(result.score, result.passed, result.reason)`,
    },
  ],
};

export const quickstartPrompt = (sdkUrls = null) => ({
  title: "Then use it from code",
  snippets: [
    {
      label: "Python",
      code: `pip install futureagi
${keysFor(sdkUrls)}

from fi.prompt import Prompt

prompt = Prompt.get_template_by_name("support-agent", label="Staging")
messages = prompt.compile(company_name="Acme", customer_question="Where is my order?")`,
    },
  ],
});

// fi-instrumentation-otel 1.5.0 is the first to read FI_TRACES_URL.
export const quickstartTracing = (project = "my-project", sdkUrls = null) => ({
  title: "Send your first trace",
  snippets: [
    {
      label: "Python",
      // register() alone sends nothing: the instrumentor plus one model call
      // is what produces the first span.
      code: `pip install -U "fi-instrumentation-otel>=1.5.0" traceai-openai openai
${keysFor(sdkUrls, { traces: true })}
export OPENAI_API_KEY="your-openai-api-key"

from fi_instrumentation import register
from fi_instrumentation.fi_types import ProjectType
from openai import OpenAI
from traceai_openai import OpenAIInstrumentor

trace_provider = register(
    project_type=ProjectType.OBSERVE,
    project_name="${project}",
)
OpenAIInstrumentor().instrument(tracer_provider=trace_provider)

client = OpenAI()
response = client.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "Say hello in one short sentence."}],
)
print(response.choices[0].message.content)`,
    },
  ],
  waiting: "Waiting for the first trace…",
});

export const QUICKSTART_GATEWAY = {
  title: "Send your first request",
  snippets: [
    {
      label: "Python",
      code: `# pip install openai
# Save this as quickstart.py, then run: python quickstart.py
import os
from openai import OpenAI

# Replace with your gateway API key (sk-agentcc-...)
os.environ["AGENTCC_API_KEY"] = "YOUR_GATEWAY_API_KEY"

client = OpenAI(
    base_url="https://gateway.futureagi.com/v1",
    api_key=os.environ["AGENTCC_API_KEY"],
)
response = client.chat.completions.create(
    model="openai/gpt-4o-mini",  # a model your gateway routes
    messages=[{"role": "user", "content": "What is the capital of France?"}],
)
print(response.choices[0].message.content)`,
    },
  ],
  waiting: "Waiting for the first request…",
};
