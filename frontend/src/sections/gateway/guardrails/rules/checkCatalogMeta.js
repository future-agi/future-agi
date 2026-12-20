// Display metadata for the Add a check catalog: categories, provider branding,
// stage badges, and search matching. Keeps catalog/index.js data pure while
// giving AddCheckDialog crisp icons, partner labels, and clean grouping.
import { seriesColor } from "src/theme/data-colors";

export const AGENT_TOOL_CHECKS = new Set(["tool-permissions", "mcp-security"]);

export const CATEGORY_GROUPS = [
  {
    id: "futureagi",
    label: "Future AGI",
    sectionTitle: "Future AGI (Protect & Evals)",
    badge: "First-party",
    icon: "guardrails",
    match: (entry) => entry.kind === "futureagi",
  },
  {
    id: "built-in",
    label: "Built-in",
    sectionTitle: "Built into the gateway",
    icon: "lock",
    match: (entry) =>
      entry.kind === "built-in" && !AGENT_TOOL_CHECKS.has(entry.name),
  },
  {
    id: "agent-tools",
    label: "Agent & Tool Security",
    shortLabel: "Agent & Tool",
    sectionTitle: "Agent & tool security",
    icon: "mcp",
    match: (entry) => AGENT_TOOL_CHECKS.has(entry.name),
  },
  {
    id: "partner",
    label: "Third-Party Partners",
    shortLabel: "Partners",
    sectionTitle: "Third-party & partner guardrails",
    icon: "integrations",
    match: (entry) =>
      entry.kind === "partner" && !AGENT_TOOL_CHECKS.has(entry.name),
  },
];

// Verified brand assets under public/logo/ and public/assets/icons/ plus
// distinct monogram styles for security partners without bundled SVG marks.
// Accent colors resolve through DS theme tokens (palette.data / palette.status)
// so both light and dark modes maintain accessible contrast.
export const PROVIDER_BRANDS = {
  futureagi: {
    partnerName: "Future AGI",
    src: "/logo/logo_single.svg",
    initials: "FA",
    accentToken: "data.0",
    firstParty: true,
  },
  llama_guard: {
    partnerName: "Meta",
    src: "/assets/icons/apps/vendor-meta.svg",
    initials: "MG",
    accentToken: "data.1",
  },
  azure_content_safety: {
    partnerName: "Microsoft Azure",
    src: "/assets/icons/apps/microsoft-azure.svg",
    initials: "AZ",
    accentToken: "status.info.solid",
  },
  presidio: {
    partnerName: "Microsoft Presidio",
    src: "/assets/icons/apps/microsoft-defender.svg",
    initials: "PR",
    accentToken: "status.info.solid",
  },
  lakera: {
    partnerName: "Lakera",
    initials: "LK",
    accentToken: "data.0",
  },
  bedrock_guardrails: {
    partnerName: "AWS Bedrock",
    src: "/assets/icons/apps/aws.svg",
    initials: "AW",
    accentToken: "data.3",
  },
  hiddenlayer: {
    partnerName: "HiddenLayer",
    initials: "HL",
    accentToken: "data.1",
  },
  aporia: {
    partnerName: "Aporia",
    initials: "AP",
    accentToken: "data.0",
  },
  pangea: {
    partnerName: "Pangea",
    initials: "PG",
    accentToken: "data.2",
  },
  dynamoai: {
    partnerName: "DynamoAI",
    initials: "DA",
    accentToken: "data.1",
  },
  enkrypt: {
    partnerName: "Enkrypt AI",
    initials: "EK",
    accentToken: "data.0",
  },
  ibm_ai: {
    partnerName: "IBM watsonx",
    src: "/assets/icons/brands/ic_brand_ibm.svg",
    initials: "IB",
    accentToken: "status.info.solid",
  },
  grayswan: {
    partnerName: "GraySwan",
    initials: "GS",
    accentToken: "data.7",
  },
  lasso: {
    partnerName: "Lasso Security",
    initials: "LS",
    accentToken: "data.4",
  },
  crowdstrike: {
    partnerName: "CrowdStrike",
    initials: "CS",
    accentToken: "status.danger.solid",
  },
  zscaler: {
    partnerName: "Zscaler",
    initials: "ZS",
    accentToken: "data.1",
  },
};

export function resolveBrandAccent(brand, theme) {
  const token = brand?.accentToken;
  if (!token || !theme?.palette) return theme?.palette?.primary?.main;
  if (token.startsWith("data.")) {
    const idx = Number(token.slice(5));
    if (Array.isArray(theme.palette.data) && theme.palette.data.length > 0) {
      return seriesColor(theme, idx);
    }
    const fallbacks = [
      theme.palette.primary.main,
      theme.palette.info.main,
      theme.palette.success.main,
      theme.palette.warning.main,
      theme.palette.secondary.main,
      theme.palette.warning.dark,
      theme.palette.success.dark,
      theme.palette.text.secondary,
    ];
    return fallbacks[idx % fallbacks.length];
  }
  if (token.startsWith("status.")) {
    const [, role, key = "solid"] = token.split(".");
    const statusVal = theme.palette.status?.[role]?.[key];
    if (statusVal) return statusVal;
    const muiRole = role === "danger" ? "error" : role;
    return theme.palette[muiRole]?.main || theme.palette.primary.main;
  }
  return theme.palette.primary.main;
}

export const CHECK_ICONS = {
  "pii-detection": "lock",
  "secret-detection": "keys",
  "prompt-injection": "guardrails",
  "content-moderation": "alertCircle",
  "keyword-blocklist": "filter",
  "topic-restriction": "properties",
  "language-detection": "policies",
  "system-prompt-protection": "lock",
  "hallucination-detection": "search",
  "data-leakage-prevention": "guardrails",
  "tool-permissions": "integrations",
  "mcp-security": "mcp",
};

export function categoryForEntry(entry) {
  return (
    CATEGORY_GROUPS.find((group) => group.match(entry)) || CATEGORY_GROUPS[1]
  );
}

export function brandForEntry(entry) {
  if (!entry?.provider) return null;
  return PROVIDER_BRANDS[entry.provider] || null;
}

export function stageMetaFor(entry) {
  if (AGENT_TOOL_CHECKS.has(entry?.name)) {
    return {
      pill: "Tool",
      longLabel: "Tool inspection · Before LLM",
      tone: "secondary",
      note: null,
    };
  }
  if (entry?.stage === "response") {
    return {
      pill: "Output",
      longLabel: "After LLM · Output",
      tone: "warning",
      note: "After LLM · reads the answer",
    };
  }
  return {
    pill: "Input",
    longLabel: "Before LLM · Input",
    tone: "info",
    note: null,
  };
}

export function requiresByokCredentials(entry) {
  if (!entry || entry.kind === "built-in" || AGENT_TOOL_CHECKS.has(entry.name)) {
    return false;
  }
  return (entry.fields || []).some(
    (field) => field.type === "password" || field.key === "endpoint",
  );
}

export function matchesCatalogSearch(entry, rawQuery) {
  const query = rawQuery.trim().toLowerCase();
  if (!query) return true;
  const brand = brandForEntry(entry);
  const category = categoryForEntry(entry);
  const stage = stageMetaFor(entry);
  const haystack = [
    entry.label,
    entry.name,
    entry.description,
    entry.provider || "",
    brand?.partnerName || "",
    category.label,
    category.sectionTitle,
    stage.pill,
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(query);
}
