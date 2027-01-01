// Brand names for the provider IDs the Add Provider dialog or the gateway
// presets. Keep in step with the labels of PROVIDER_PRESETS in
// AddProviderDialog.jsx.
const PROVIDER_LABELS = Object.freeze({
  openai: "OpenAI",
  anthropic: "Anthropic",
  google: "Google (Gemini)",
  vertex: "Google Vertex AI",
  azure: "Azure OpenAI",
  cohere: "Cohere",
  bedrock: "AWS Bedrock",
  groq: "Groq",
  together: "Together AI",
  fireworks: "Fireworks AI",
  greenpt: "GreenPT",
  mistral: "Mistral AI",
  morse: "Morse",
  perplexity: "Perplexity",
  "perplexity-chat": "Perplexity Sonar (Chat)",
  cerebras: "Cerebras",
  deepinfra: "DeepInfra",
  huggingface: "Hugging Face",
  anyscale: "Anyscale",
  replicate: "Replicate",
  xai: "xAI",
  openrouter: "OpenRouter",
  telnyx: "Telnyx",
  deepgram: "Deepgram",
  "api-route": "API Route",
  typesafe: "TypeSafe",
  "perplexity-decider": "Perplexity Decider",
});

const asText = (value) => (value == null ? "" : String(value).trim());

// The name to show for a provider: its own display name, else the brand name
// of a known ID, else the ID as saved. "Provider N" only when it has neither.
export function providerDisplayName(provider, index) {
  const id = asText(provider?.name || provider?.provider_name || provider?.id);
  const displayName = asText(provider?.display_name);
  // Saving without a display name stores the ID in its place.
  if (displayName && displayName !== id) return displayName;
  if (id) return Object.hasOwn(PROVIDER_LABELS, id) ? PROVIDER_LABELS[id] : id;
  return typeof index === "number" ? `Provider ${index + 1}` : "Provider";
}
