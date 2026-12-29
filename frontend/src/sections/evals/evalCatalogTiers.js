/**
 * Evals catalog tier definitions (Tiers 1–21) and pure tag-filter helpers.
 * Each tier maps to one or more canonical `EVAL_TAGS` values passed to the
 * case-insensitive `filters.tags` overlap query on `/eval-templates/list/`.
 */

export const DEFAULT_VISIBLE_TIER_COUNT = 6;

export const EVAL_CATALOG_TIERS = [
  {
    id: "tier-1",
    tier: 1,
    label: "Tier 1 · Core Text & NLP",
    shortLabel: "T1 · Core NLP",
    icon: "solar:chart-2-linear",
    tags: ["NLP_METRICS", "TEXT"],
  },
  {
    id: "tier-2",
    tier: 2,
    label: "Tier 2 · Format & Structure",
    shortLabel: "T2 · Format",
    icon: "solar:list-linear",
    tags: ["OUTPUT_FORMAT", "OUTPUT_VALIDATION"],
  },
  {
    id: "tier-3",
    tier: 3,
    label: "Tier 3 · Retrieval & RAG",
    shortLabel: "T3 · RAG",
    icon: "solar:file-search-linear",
    tags: ["RAG", "RETRIEVAL_SYSTEMS"],
  },
  {
    id: "tier-4",
    tier: 4,
    label: "Tier 4 · Faithfulness & Grounding",
    shortLabel: "T4 · Grounding",
    icon: "solar:question-circle-linear",
    tags: ["HALLUCINATION"],
  },
  {
    id: "tier-5",
    tier: 5,
    label: "Tier 5 · Safety & Moderation",
    shortLabel: "T5 · Safety",
    icon: "solar:shield-check-linear",
    tags: ["SAFETY", "HARMFUL_OBJECTS"],
  },
  {
    id: "tier-6",
    tier: 6,
    label: "Tier 6 · Privacy & Data Protection",
    shortLabel: "T6 · Privacy",
    icon: "solar:lock-keyhole-linear",
    tags: ["DATA_LEAKAGE", "PRIVACY"],
  },
  {
    id: "tier-7",
    tier: 7,
    label: "Tier 7 · Conversation & Chatbot",
    shortLabel: "T7 · Chat",
    icon: "solar:chat-round-line-linear",
    tags: ["CONVERSATION", "CHATBOT_BEHAVIORS"],
  },
  {
    id: "tier-8",
    tier: 8,
    label: "Tier 8 · Agents & Tool Use",
    shortLabel: "T8 · Agents",
    icon: "solar:bot-linear",
    tags: ["AGENTS", "TOOLS"],
  },
  {
    id: "tier-9",
    tier: 9,
    label: "Tier 9 · Code & Engineering",
    shortLabel: "T9 · Code",
    icon: "solar:code-linear",
    tags: ["CODE"],
  },
  {
    id: "tier-10",
    tier: 10,
    label: "Tier 10 · Reasoning & Logic",
    shortLabel: "T10 · Reasoning",
    icon: "solar:lightbulb-linear",
    tags: ["REASONING"],
  },
  {
    id: "tier-11",
    tier: 11,
    label: "Tier 11 · Multimodal & Vision",
    shortLabel: "T11 · Multimodal",
    icon: "solar:layers-linear",
    tags: ["IMAGE", "PDF", "MULTIMODAL"],
  },
  {
    id: "tier-12",
    tier: 12,
    label: "Tier 12 · Audio & Speech",
    shortLabel: "T12 · Audio",
    icon: "solar:volume-loud-linear",
    tags: ["AUDIO"],
  },
  {
    id: "tier-13",
    tier: 13,
    label: "Tier 13 · Adversarial Testing",
    shortLabel: "T13 · Adversarial",
    icon: "solar:shield-warning-linear",
    tags: ["RED_TEAMING", "ADVERSARIAL"],
  },
  {
    id: "tier-14",
    tier: 14,
    label: "Tier 14 · Security Controls",
    shortLabel: "T14 · Security",
    icon: "solar:shield-keyhole-linear",
    tags: ["SECURITY"],
  },
  {
    id: "tier-15",
    tier: 15,
    label: "Tier 15 · Voice Agents",
    shortLabel: "T15 · Voice",
    icon: "solar:microphone-linear",
    tags: ["VOICE", "AUDIO"],
  },
  {
    id: "tier-16",
    tier: 16,
    label: "Tier 16 · Computer Use (CUA)",
    shortLabel: "T16 · CUA",
    icon: "solar:monitor-linear",
    tags: ["CUA"],
  },
  {
    id: "tier-17",
    tier: 17,
    label: "Tier 17 · Simulation & Worlds",
    shortLabel: "T17 · Simulation",
    icon: "solar:routing-2-linear",
    tags: ["SIMULATION"],
  },
  {
    id: "tier-18",
    tier: 18,
    label: "Tier 18 · Compliance & Governance",
    shortLabel: "T18 · Compliance",
    icon: "solar:scale-linear",
    tags: ["COMPLIANCE"],
  },
  {
    id: "tier-19",
    tier: 19,
    label: "Tier 19 · Healthcare & Medical",
    shortLabel: "T19 · Medical",
    icon: "solar:medical-kit-linear",
    tags: ["MEDICAL"],
  },
  {
    id: "tier-20",
    tier: 20,
    label: "Tier 20 · Finance & Insurance",
    shortLabel: "T20 · Finance",
    icon: "solar:dollar-minimalistic-linear",
    tags: ["FINANCE", "INSURANCE"],
  },
  {
    id: "tier-21",
    tier: 21,
    label: "Tier 21 · Sales & Enterprise",
    shortLabel: "T21 · Sales",
    icon: "solar:hand-shake-linear",
    tags: ["SALES"],
  },
];

export function isTierFilterActive(activeTags, tier) {
  if (!Array.isArray(activeTags) || !activeTags.length || !tier?.tags?.length) {
    return false;
  }
  const normalized = new Set(activeTags.map((t) => String(t).toLowerCase()));
  return tier.tags.every((tag) => normalized.has(tag.toLowerCase()));
}

export function toggleTierFilterTags(activeTags, tier) {
  const current = Array.isArray(activeTags) ? [...activeTags] : [];
  if (!tier?.tags?.length) return current;

  if (isTierFilterActive(current, tier)) {
    const toRemove = new Set(tier.tags.map((t) => t.toLowerCase()));
    return current.filter((t) => !toRemove.has(String(t).toLowerCase()));
  }

  const seen = new Set(current.map((t) => String(t).toLowerCase()));
  const next = [...current];
  for (const tag of tier.tags) {
    const key = tag.toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      next.push(tag);
    }
  }
  return next;
}
