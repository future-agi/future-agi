// Curated "Start from a task" intents and discovery strips for the 1-click
// Connectors & MCP marketplace. Matches backend `task_intents` slugs when
// present and falls back cleanly to catalog app IDs, categories, and tags.

export const POPULAR_CONNECTOR_SLUGS = [
  "gmail",
  "github",
  "slack",
  "google-calendar",
  "notion",
  "linear",
  "hubspot",
  "salesforce",
  "jira",
  "atlassian",
  "google-sheets",
  "google-drive",
  "figma",
];

export const INSTANT_CONNECTOR_SLUGS = [
  "perplexity",
  "perplexity-ai",
  "firecrawl",
  "tavily",
  "exa",
  "serpapi",
  "elevenlabs",
  "apify",
  "deepgram",
  "jina-ai",
  "jina",
  "brave-search",
  "parallel-search",
  "serper",
  "browserbase",
];

export const TASK_INTENTS = [
  {
    id: "send-email",
    aliases: ["send_email", "email", "send-an-email"],
    label: "Send an email",
    hint: "Gmail · Outlook",
    icon: "solar:letter-linear",
    apps: [
      "gmail",
      "microsoft-outlook",
      "outlook",
      "resend",
      "agentmail",
      "mailgun",
      "sendgrid",
      "postmark",
      "mailchimp",
      "brevo",
    ],
    categories: ["email"],
    tags: ["email", "mail"],
  },
  {
    id: "create-issue",
    aliases: ["create_issue", "issues", "create-an-issue", "project-tracking"],
    label: "Create an issue",
    hint: "Linear · Jira · GitHub",
    icon: "solar:checklist-minimalistic-linear",
    apps: [
      "linear",
      "jira",
      "atlassian",
      "github",
      "gitlab",
      "bitbucket",
      "asana",
      "clickup",
      "trello",
      "monday",
      "shortcut",
      "sentry",
    ],
    categories: ["issue-tracking"],
    tags: ["issues", "tickets", "bug-tracking", "project-management"],
  },
  {
    id: "read-messages",
    aliases: ["read_messages", "messaging", "chat", "team-chat"],
    label: "Read messages",
    hint: "Slack · Teams · Discord",
    icon: "solar:chat-round-dots-linear",
    apps: [
      "slack",
      "microsoft-teams",
      "teams",
      "discord",
      "intercom",
      "front",
      "zendesk",
      "telegram",
      "whatsapp",
    ],
    categories: ["communication", "communications", "chat"],
    tags: ["chat", "messaging", "slack"],
  },
  {
    id: "schedule-meeting",
    aliases: ["schedule_meeting", "calendar", "scheduling", "schedule-a-meeting"],
    label: "Schedule a meeting",
    hint: "Google Calendar · Calendly",
    icon: "solar:calendar-linear",
    apps: [
      "google-calendar",
      "calendly",
      "cal",
      "cal-com",
      "zoom",
      "google-meet",
      "microsoft-outlook",
      "webex",
    ],
    categories: ["scheduling", "calendar"],
    tags: ["calendar", "meetings", "scheduling"],
  },
  {
    id: "search-scrape-web",
    aliases: [
      "search_scrape_web",
      "search_web",
      "web_search",
      "scrape",
      "research",
    ],
    label: "Search & scrape web",
    hint: "Perplexity · Firecrawl · Exa · Tavily",
    icon: "solar:global-linear",
    apps: [
      "perplexity",
      "perplexity-ai",
      "firecrawl",
      "exa",
      "tavily",
      "serpapi",
      "serper",
      "brave-search",
      "apify",
      "jina-ai",
      "jina",
      "browserbase",
      "parallel-search",
      "scrapingbee",
      "scrapegraphai",
      "diffbot",
      "you-com",
      "kagi",
    ],
    categories: ["research", "search"],
    tags: ["search", "scrape", "crawl", "web-search", "research"],
  },
  {
    id: "update-crm",
    aliases: [
      "update_crm",
      "update_crm_deal",
      "crm",
      "sales",
      "update-a-crm-deal",
    ],
    label: "Update a CRM deal",
    hint: "HubSpot · Salesforce · Attio",
    icon: "solar:chart-square-linear",
    apps: [
      "hubspot",
      "salesforce",
      "attio",
      "pipedrive",
      "zoho-crm",
      "close",
      "apollo",
      "gong",
      "intercom",
      "zendesk",
    ],
    categories: ["crm", "sales"],
    tags: ["crm", "deals", "sales", "leads"],
  },
  {
    id: "write-doc",
    aliases: ["write_doc", "docs", "documents", "write-a-doc", "knowledge"],
    label: "Write a doc",
    hint: "Notion · Confluence · Google Docs",
    icon: "solar:document-text-linear",
    apps: [
      "notion",
      "confluence",
      "google-docs",
      "coda",
      "google-drive",
      "google-sheets",
      "google-slides",
      "airtable",
      "dropbox",
      "box",
      "miro",
      "figma",
    ],
    categories: ["docs", "knowledge"],
    tags: ["docs", "wiki", "notes", "documents"],
  },
];

const INTENT_BY_ID = new Map(TASK_INTENTS.map((item) => [item.id, item]));

function normalizeSlug(value) {
  return String(value || "")
    .trim()
    .toLowerCase()
    .replace(/[\s_]+/g, "-");
}

export function findTaskIntent(intentId) {
  const norm = normalizeSlug(intentId);
  if (!norm) return null;
  if (INTENT_BY_ID.has(norm)) return INTENT_BY_ID.get(norm);
  return (
    TASK_INTENTS.find((intent) =>
      intent.aliases.some((alias) => normalizeSlug(alias) === norm),
    ) || null
  );
}

export function matchesTaskIntent(app, intentId) {
  const intent = findTaskIntent(intentId);
  if (!intent || !app) return false;

  // 1. Prefer explicit backend `task_intents` annotations when present.
  const declared = Array.isArray(app.task_intents) ? app.task_intents : [];
  if (declared.length > 0) {
    const allowed = new Set([intent.id, ...intent.aliases].map(normalizeSlug));
    if (declared.some((tag) => allowed.has(normalizeSlug(tag)))) {
      return true;
    }
  }

  // 2. Match canonical app IDs and grouped variant IDs.
  const appIds = [
    app.id,
    app.canonicalId,
    ...(Array.isArray(app.variantIds) ? app.variantIds : []),
  ]
    .filter(Boolean)
    .map(normalizeSlug);
  const intentApps = new Set(intent.apps.map(normalizeSlug));
  if (appIds.some((id) => intentApps.has(id))) {
    return true;
  }

  // 3. Match categories and tags as fallback.
  const categories = [
    app.ee_category,
    ...(Array.isArray(app.categories) ? app.categories : []),
  ]
    .filter(Boolean)
    .map(normalizeSlug);
  const intentCats = new Set(intent.categories.map(normalizeSlug));
  if (categories.some((cat) => intentCats.has(cat))) {
    return true;
  }

  const tags = (Array.isArray(app.tags) ? app.tags : []).map(normalizeSlug);
  const intentTags = new Set(intent.tags.map(normalizeSlug));
  return tags.some((tag) => intentTags.has(tag));
}

export function rankForTaskIntent(apps, intentId) {
  const intent = findTaskIntent(intentId);
  if (!intent) return apps;
  const rankMap = new Map(
    intent.apps.map((slug, idx) => [normalizeSlug(slug), idx]),
  );
  return [...apps].sort((a, b) => {
    const aRank =
      rankMap.get(normalizeSlug(a.canonicalId || a.id)) ??
      rankMap.get(normalizeSlug(a.id)) ??
      999;
    const bRank =
      rankMap.get(normalizeSlug(b.canonicalId || b.id)) ??
      rankMap.get(normalizeSlug(b.id)) ??
      999;
    if (aRank !== bRank) return aRank - bRank;
    return String(a.name || "").localeCompare(String(b.name || ""));
  });
}
