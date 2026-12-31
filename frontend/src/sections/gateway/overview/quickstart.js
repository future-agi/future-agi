// Copy-only recipes. Configuration, measured provider health and model
// compatibility are separate facts; constructing code never sends a request.
import { providerStatusKey, PROVIDER_STATUS } from "../providers/provider-rows";
import { managedVerdict } from "../models/catalogRows";
import { orgModelPageId } from "../models/orgServed";
import { inAsyncMain } from "../models/snippets";
import { MANAGED_MODE_LABEL } from "../utils/providerLabel";
import { PLACEHOLDER_BASE_URL, trimBaseUrl } from "../utils/snippetBaseUrl";

export const API_KEY_ENV = "AGENTCC_API_KEY";

// Hosted/public versus self-hosted/placeholder policy stays with the caller.
export function baseUrlOf(baseUrl) {
  return trimBaseUrl(baseUrl) || PLACEHOLDER_BASE_URL;
}

// The address the gateway reports, trimmed, when it is a web URL at all
// (loopback and in-cluster hosts included; snippetBaseUrl decides whether a
// reader elsewhere could call it). "" for none, a non-web value or the
// placeholder itself.
export function reportedBaseUrl(baseUrl) {
  const url = trimBaseUrl(baseUrl);
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return "";
  }
  if (!["http:", "https:"].includes(parsed.protocol)) return "";
  if (parsed.hostname.toLowerCase() === "your_gateway_url") return "";
  return url;
}

const shellQuote = (value) => `'${value.replace(/'/g, "'\\''")}'`;

const anthropicBaseUrl = (url) => url.replace(/\/v1\/?$/, "");

export function quickstartSnippets(baseUrl, model) {
  const url = baseUrlOf(baseUrl);
  const anthropicUrl = anthropicBaseUrl(url);
  const name = JSON.stringify(model);
  const body = [
    "{",
    `    "model": ${name},`,
    '    "messages": [{"role": "user", "content": "Hello"}]',
    "  }",
  ].join("\n");
  return [
    {
      key: "curl",
      label: "cURL",
      code: [
        `curl ${shellQuote(`${url}/chat/completions`)} \\`,
        `  -H "Authorization: Bearer $${API_KEY_ENV}" \\`,
        '  -H "Content-Type: application/json" \\',
        `  -d ${shellQuote(body)}`,
      ].join("\n"),
    },
    {
      key: "python",
      label: "Python",
      code: [
        "# Install: python -m pip install openai",
        "import os",
        "from openai import OpenAI",
        "",
        "client = OpenAI(",
        `    base_url=${JSON.stringify(url)},`,
        `    api_key=os.environ["${API_KEY_ENV}"],`,
        ")",
        "",
        "response = client.chat.completions.create(",
        `    model=${name},`,
        '    messages=[{"role": "user", "content": "Hello"}],',
        ")",
        "print(response.choices[0].message.content)",
      ].join("\n"),
    },
    {
      key: "typescript",
      label: "TypeScript",
      code: [
        "// Install: npm install openai",
        'import OpenAI from "openai";',
        "",
        "const client = new OpenAI({",
        `  baseURL: ${JSON.stringify(url)},`,
        `  apiKey: process.env.${API_KEY_ENV},`,
        "});",
        "",
        ...inAsyncMain([
          "const response = await client.chat.completions.create({",
          `  model: ${name},`,
          '  messages: [{ role: "user", content: "Hello" }],',
          "});",
          "console.log(response.choices[0].message.content);",
        ]),
      ].join("\n"),
    },
    {
      key: "anthropic",
      label: "Anthropic",
      code: [
        "// Install: npm install @anthropic-ai/sdk",
        'import Anthropic from "@anthropic-ai/sdk";',
        "",
        "const client = new Anthropic({",
        `  baseURL: ${JSON.stringify(anthropicUrl)},`,
        `  apiKey: process.env.${API_KEY_ENV},`,
        "});",
        "",
        ...inAsyncMain([
          "const message = await client.messages.create({",
          `  model: ${name},`,
          "  max_tokens: 1024,",
          '  messages: [{ role: "user", content: "Hello" }],',
          "});",
          "console.log(message.content);",
        ]),
      ].join("\n"),
    },
    {
      key: "vercel",
      label: "Vercel AI SDK",
      code: [
        "// Install: npm install ai @ai-sdk/openai",
        'import { generateText } from "ai";',
        'import { createOpenAI } from "@ai-sdk/openai";',
        "",
        "const gateway = createOpenAI({",
        `  baseURL: ${JSON.stringify(url)},`,
        `  apiKey: process.env.${API_KEY_ENV},`,
        "});",
        "",
        ...inAsyncMain([
          "const { text } = await generateText({",
          `  model: gateway(${name}),`,
          '  prompt: "Hello",',
          "});",
          "console.log(text);",
        ]),
      ].join("\n"),
    },
    {
      key: "omega",
      label: "Omega SDK",
      code: [
        "// Install: npm install @future-agi/omega-sdk",
        `// Set ${API_KEY_ENV} (and AGENTCC_BASE_URL=${url}) before running.`,
        'import { agent, runAgent } from "@future-agi/omega-sdk";',
        "",
        `const model = ${name};`,
        "const assistant = agent({",
        '  name: "Assistant",',
        '  instructions: "You are a helpful assistant.",',
        "  model: `futureagi:${model}`,",
        "});",
        "",
        ...inAsyncMain([
          'const result = await runAgent(assistant, "Hello");',
          "console.log(result.content);",
        ]),
      ].join("\n"),
    },
  ];
}

export function discoverySnippets(baseUrl) {
  const url = baseUrlOf(baseUrl);
  return [
    {
      key: "curl",
      label: "cURL",
      code: [
        `# First set ${API_KEY_ENV} to your gateway API key:`,
        `# export ${API_KEY_ENV}="YOUR_GATEWAY_API_KEY"`,
        `curl ${shellQuote(`${url}/models`)} \\`,
        `  -H "Authorization: Bearer $${API_KEY_ENV}"`,
      ].join("\n"),
    },
    {
      key: "python",
      label: "Python",
      code: [
        "# Install: python -m pip install openai",
        `# Set ${API_KEY_ENV} to your gateway API key before running.`,
        "import os",
        "from openai import OpenAI",
        "",
        "client = OpenAI(",
        `    base_url=${JSON.stringify(url)},`,
        `    api_key=os.environ["${API_KEY_ENV}"],`,
        ")",
        "for model in client.models.list():",
        "    print(model.id)",
      ].join("\n"),
    },
    {
      key: "typescript",
      label: "TypeScript",
      code: [
        "// Install: npm install openai",
        `// Set ${API_KEY_ENV} to your gateway API key before running.`,
        'import OpenAI from "openai";',
        "",
        "const client = new OpenAI({",
        `  baseURL: ${JSON.stringify(url)},`,
        `  apiKey: process.env.${API_KEY_ENV},`,
        "});",
        "",
        ...inAsyncMain([
          "for await (const model of client.models.list()) {",
          "  console.log(model.id);",
          "}",
        ]),
      ].join("\n"),
    },
  ];
}

const READINESS_LABEL = {
  healthy: "Configured; provider measured healthy",
  degraded: "Configured; some recent requests to this provider failed",
};

// Measured healthy first, then unmeasured, a provider with failures last.
const routeOrder = ({ health }) =>
  health === "healthy" ? 0 : health === "degraded" ? 2 : 1;

const modelName = (model) =>
  typeof model === "string" ? model : model?.id || model?.name;

/**
 * BP-09 contract: pure, preferred-first configured routes with exact `id` for
 * requests and model pages, original `provider`/`model`, health/healthLabel,
 * readiness/readinessLabel and compatibility (unverified | reported-chat).
 * This does NOT prove that a particular gateway key's allowlists permit a
 * route. Consumers must check those separately. No managed default is guessed.
 */
export function configuredRouteCandidates(providers) {
  const list = Array.isArray(providers) ? providers : [];
  // orgModelPageId consumes string model IDs, not optional metadata objects.
  const normalized = list.map((provider) => ({
    ...provider,
    models: (Array.isArray(provider?.models) ? provider.models : [])
      .map(modelName)
      .filter((name) => typeof name === "string" && name),
  }));
  const seen = new Set();
  const candidates = list.flatMap((provider) => {
    const status = providerStatusKey(provider);
    // The providers read's status is the gateway's breaker, not the org's own
    // failures: at 50% or more failed, never call the provider healthy.
    const health =
      status === "healthy" && Number(provider?.error_rate) >= 50
        ? "unknown"
        : status;
    // `pushed` is optional in the providers read: only an explicit false says
    // the gateway does not have the provider.
    if (
      !provider ||
      provider.pushed === false ||
      provider.healthy === false ||
      ["unhealthy", "not_pushed"].includes(health)
    )
      return [];
    const providerId = String(provider.id || provider.name || "");
    return (Array.isArray(provider.models) ? provider.models : []).flatMap(
      (model) => {
        const name = modelName(model);
        const type = typeof model === "object" && model?.type;
        if (type && type !== "chat" && type !== "unknown") return [];
        const id = orgModelPageId(normalized, providerId, name);
        if (!id || seen.has(id)) return [];
        seen.add(id);
        return [
          {
            id,
            provider: providerId,
            model: name,
            health,
            healthLabel: PROVIDER_STATUS[health].label,
            readiness: "configured",
            readinessLabel:
              READINESS_LABEL[health] || "Configured; health is unmeasured",
            compatibility: type === "chat" ? "reported-chat" : "unverified",
          },
        ];
      },
    );
  });
  return candidates.sort((a, b) => routeOrder(a) - routeOrder(b));
}

/**
 * Whether an own provider the gateway has is left out of the routes above
 * because most of its recent requests failed, so that a page without a route
 * can say so and not ask for a provider that is already there.
 */
export function hasUnhealthyProvider(providers) {
  return (Array.isArray(providers) ? providers : []).some(
    (provider) =>
      provider?.pushed === true && providerStatusKey(provider) === "unhealthy",
  );
}

/**
 * The managed catalog's models that Future AGI credits can pay for (chat,
 * priced, not retired or withheld: catalogRows.js managedVerdict), as request
 * candidates in catalog order. `id` is the catalog model id the request names
 * and `provider` the id a key's provider list must allow. Call only when
 * credits are ready (setupReadiness' `managed`); nothing is preselected.
 */
export function creditRouteCandidates(models) {
  const seen = new Set();
  return (Array.isArray(models) ? models : []).flatMap((model) => {
    const id = typeof model?.id === "string" ? model.id : "";
    if (!id || seen.has(id) || !managedVerdict(model).sold) return [];
    seen.add(id);
    return [
      {
        id,
        provider: String(model.provider || ""),
        model: id,
        billing: "managed",
        healthLabel: MANAGED_MODE_LABEL,
        readiness: "credits",
        readinessLabel: `Runs on ${MANAGED_MODE_LABEL}`,
        compatibility: "reported-chat",
      },
    ];
  });
}

export function quickstartChoice(providers) {
  return configuredRouteCandidates(providers)[0] || null;
}

export function quickstartModel(providers) {
  return quickstartChoice(providers)?.id || null;
}
