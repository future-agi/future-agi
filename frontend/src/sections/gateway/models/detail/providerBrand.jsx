import React from "react";
import PropTypes from "prop-types";
import { useTheme } from "@mui/material/styles";

import { LogoMark } from "../../components/frame";

import { HOSTED_GATEWAY_URL } from "../../utils/gatewayUrl";
import {
  curlSnippet,
  gatewayBaseUrl,
  pythonSnippet,
  typescriptSnippet,
} from "../snippets";

const VENDOR_ICON_MAP = {
  anthropic: { light: "/assets/icons/apps/vendor-anthropic.svg" },
  openai: {
    light: "/assets/icons/apps/openai.svg",
    dark: "/assets/icons/apps/openai-dark.svg",
  },
  google: { light: "/assets/icons/apps/vendor-google.svg" },
  gemini: { light: "/assets/icons/apps/vendor-google.svg" },
  "x-ai": {
    light: "/assets/icons/apps/vendor-xai.svg",
    dark: "/assets/icons/apps/vendor-xai-dark.svg",
  },
  xai: {
    light: "/assets/icons/apps/vendor-xai.svg",
    dark: "/assets/icons/apps/vendor-xai-dark.svg",
  },
  deepseek: { light: "/assets/icons/apps/vendor-deepseek.svg" },
  mistral: { light: "/assets/icons/apps/vendor-mistral.svg" },
  mistralai: { light: "/assets/icons/apps/vendor-mistral.svg" },
  "mistral-ai": { light: "/assets/icons/apps/vendor-mistral.svg" },
  meta: { light: "/assets/icons/apps/vendor-meta.svg" },
  "meta-llama": { light: "/assets/icons/apps/vendor-meta.svg" },
  qwen: { light: "/assets/icons/apps/vendor-qwen.svg" },
  perplexity: { light: "/assets/icons/apps/vendor-perplexity.svg" },
};

export function resolveVendorLogo(vendorOrModelId, mode = "light") {
  const raw = String(vendorOrModelId || "").toLowerCase();
  const prefix = raw.includes("/") ? raw.split("/")[0] : raw;
  const entry = VENDOR_ICON_MAP[prefix] || VENDOR_ICON_MAP[raw];
  if (!entry) return null;
  return mode === "dark" && entry.dark ? entry.dark : entry.light;
}

export function ProviderLogoBadge({ vendor, modelId, size = 40 }) {
  const theme = useTheme();
  const name = vendor || modelId || "AI";
  const src = resolveVendorLogo(name, theme.palette.mode);
  return (
    <LogoMark
      name={String(name).split("/")[0]}
      src={src || undefined}
      size={size}
      framed
    />
  );
}

ProviderLogoBadge.propTypes = {
  vendor: PropTypes.string,
  modelId: PropTypes.string,
  size: PropTypes.number,
};

const shellQuote = (text) => `'${String(text ?? "").replace(/'/g, "'\\''")}'`;

export function buildModelQuickstartSnippets({
  modelId,
  baseUrl,
  prompt = "Explain how to optimize a slow SQL query in 3 bullet points.",
  systemPrompt = "",
  temperature,
  maxTokens = 1024,
  stream = true,
}) {
  const messages = [
    ...(systemPrompt?.trim()
      ? [{ role: "system", content: systemPrompt.trim() }]
      : []),
    { role: "user", content: prompt },
  ];
  const params = {};
  if (temperature !== undefined && temperature !== null && temperature !== "") {
    params.temperature = temperature;
  }
  if (maxTokens !== undefined && maxTokens !== null && maxTokens !== "") {
    params.max_tokens = maxTokens;
  }
  const options = {
    stream,
    request: {
      model: modelId,
      messages,
      stream,
      ...params,
    },
  };

  const pyHint =
    "# Export AGENTCC_API_KEY (starts with sk-agentcc-...) from Gateway keys";
  const tsHint =
    "// Set AGENTCC_API_KEY (starts with sk-agentcc-...) from Gateway keys";
  const gatewayUrl = gatewayBaseUrl(baseUrl);
  // `futureagi:` sends the model to this gateway. Without it the command line
  // reads the first part of the name as one of its own providers.
  const cliLines = [
    pyHint,
    ...(gatewayUrl === HOSTED_GATEWAY_URL
      ? []
      : [`export AGENTCC_BASE_URL=${shellQuote(gatewayUrl)}`]),
    "# Stream a live response directly from your terminal",
    `omega chat --model ${shellQuote(`futureagi:${modelId}`)} \\`,
    ...(params.max_tokens !== undefined
      ? [`  --max-output-tokens ${params.max_tokens} \\`]
      : []),
    `  ${shellQuote(prompt)}`,
  ];

  return {
    python: {
      label: "OpenAI SDK Python",
      code: `${pyHint}\n${pythonSnippet(baseUrl, modelId, options)}`,
    },
    typescript: {
      label: "TypeScript",
      code: `${tsHint}\n${typescriptSnippet(baseUrl, modelId, options)}`,
    },
    curl: {
      label: "cURL",
      code: `${pyHint}\n${curlSnippet(baseUrl, modelId, options)}`,
    },
    cli: {
      label: "Omega CLI",
      code: cliLines.join("\n"),
    },
  };
}
