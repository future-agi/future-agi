import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import { useTheme } from "@mui/material/styles";

const VENDOR_ICON_MAP = {
  anthropic: { light: "/assets/icons/apps/vendor-anthropic.svg" },
  openai: {
    light: "/assets/icons/apps/vendor-openai.svg",
    dark: "/assets/icons/apps/vendor-openai-dark.svg",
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
  const src = resolveVendorLogo(vendor || modelId, theme.palette.mode);
  const label = String(vendor || modelId || "AI")
    .split("/")[0]
    .slice(0, 2)
    .toUpperCase();

  return (
    <Box
      aria-hidden="true"
      sx={{
        width: size,
        height: size,
        borderRadius: size >= 36 ? 1.5 : 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
        overflow: "hidden",
      }}
    >
      {src ? (
        <img
          src={src}
          alt=""
          width={Math.round(size * 0.6)}
          height={Math.round(size * 0.6)}
          style={{ display: "block", objectFit: "contain" }}
        />
      ) : (
        <Box
          component="span"
          sx={{ fontSize: Math.round(size * 0.34), fontWeight: 600, color: "text.primary" }}
        >
          {label}
        </Box>
      )}
    </Box>
  );
}

ProviderLogoBadge.propTypes = {
  vendor: PropTypes.string,
  modelId: PropTypes.string,
  size: PropTypes.number,
};

export function buildModelQuickstartSnippets({
  modelId,
  baseUrl = "https://gateway.futureagi.com/v1",
  prompt = "Explain how to optimize a slow SQL query in 3 bullet points.",
  systemPrompt = "",
  temperature = 0.7,
  maxTokens = 1024,
  tools = null,
}) {
  const cleanBase = String(baseUrl || "https://gateway.futureagi.com/v1").replace(/\/+$/, "");
  const messages = [
    ...(systemPrompt ? [{ role: "system", content: systemPrompt }] : []),
    { role: "user", content: prompt },
  ];
  const payload = {
    model: modelId,
    messages,
    temperature,
    max_tokens: maxTokens,
    stream: true,
    ...(tools && tools.length ? { tools } : {}),
  };

  const jsonCompact = JSON.stringify(payload, null, 2);

  return {
    python: {
      label: "OpenAI SDK Python",
      code: `from openai import OpenAI

client = OpenAI(
    base_url="${cleanBase}",
    api_key="fagi_live_...",  # Your Future AGI Gateway key
)

stream = client.chat.completions.create(
    model="${modelId}",
    messages=${JSON.stringify(messages, null, 4)},
    temperature=${temperature},
    max_tokens=${maxTokens},
    stream=True,${tools && tools.length ? `\n    tools=${JSON.stringify(tools, null, 4)},` : ""}
)

for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="", flush=True)`,
    },
    typescript: {
      label: "TypeScript",
      code: `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${cleanBase}",
  apiKey: process.env.FUTUREAGI_GATEWAY_KEY,
});

const stream = await client.chat.completions.create({
  model: "${modelId}",
  messages: ${JSON.stringify(messages, null, 2)},
  temperature: ${temperature},
  max_tokens: ${maxTokens},
  stream: true,${tools && tools.length ? `\n  tools: ${JSON.stringify(tools, null, 2)},` : ""}
});

for await (const chunk of stream) {
  process.stdout.write(chunk.choices[0]?.delta?.content ?? "");
}`,
    },
    curl: {
      label: "cURL",
      code: `curl ${cleanBase}/chat/completions \\
  -H "Authorization: Bearer $FUTUREAGI_GATEWAY_KEY" \\
  -H "Content-Type: application/json" \\
  -d '${jsonCompact.replace(/'/g, "'\\''")}'`,
    },
    cli: {
      label: "Omega CLI",
      code: `# Stream a live response directly from your terminal
omega chat --model "${modelId}" \\
  --temperature ${temperature} \\
  --max-tokens ${maxTokens} \\
  "${prompt.replace(/"/g, '\\"')}"`,
    },
  };
}
