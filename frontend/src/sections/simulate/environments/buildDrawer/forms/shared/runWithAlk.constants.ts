export const DEFAULT_REPO_PATH = "./your-repo";
export const DEFAULT_BUNDLE_PATH = "./your-bundle";
export const DEFAULT_RUN_COUNT = 10;
// The version the docs pin and whose `harness auto` flags this copy matches.
export const ALK_VERSION = "0.3.8";

// Both pages exist on future-agi/docs main and dev
// (src/pages/docs/sdk/agent-learning-kit/{cli,framework-adapters}.mdx).
export const ALK_DOCS_BASE_URL =
  "https://docs.futureagi.com/docs/sdk/agent-learning-kit";
export const ALK_LOCAL_DOCS_URL = `${ALK_DOCS_BASE_URL}/cli`;
export const ALK_FRAMEWORKS_DOCS_URL = `${ALK_DOCS_BASE_URL}/framework-adapters`;

export interface NetworkBoundarySegment {
  text: string;
  mono?: boolean;
}

export interface NetworkBoundaryRow {
  id: string;
  label: string;
  badge: string;
  tone: "neutral" | "success";
  detail: readonly NetworkBoundarySegment[];
}

export interface AlkNeedChip {
  id: string;
  label: string;
  detail: string;
}

export interface AlkDocLink {
  id: string;
  label: string;
  href: string;
}

export const ALK_TOGGLE_LABEL = "Run it on your machine with ALK";

export const ALK_NETWORK_ROWS: readonly NetworkBoundaryRow[] = [
  {
    id: "model-steps",
    label: "Model steps",
    badge: "Gemini",
    tone: "neutral",
    detail: [
      { text: "Agent Command Center or Vertex, with your key (" },
      { text: "AGENTCC_API_KEY", mono: true },
      { text: ")." },
    ],
  },
  {
    id: "agent-calls",
    label: "Your agent's own calls",
    badge: "Your agent",
    tone: "neutral",
    detail: [{ text: "Whatever your agent calls." }],
  },
  {
    id: "future-agi",
    label: "Future AGI",
    badge: "With FI keys",
    tone: "neutral",
    detail: [
      { text: "Only with FI keys in your shell; " },
      { text: "--local-only", mono: true },
      { text: " stops it." },
    ],
  },
  {
    id: "builds",
    label: "Builds",
    badge: "On build",
    tone: "neutral",
    detail: [{ text: "Package and image downloads." }],
  },
  {
    id: "anything-else",
    label: "Anything else from ALK",
    badge: "None",
    tone: "success",
    detail: [{ text: "No analytics and no update check." }],
  },
];

export const ALK_NEEDS: readonly AlkNeedChip[] = [
  {
    id: "python",
    label: "Python",
    detail: "3.10+",
  },
  {
    id: "docker",
    label: "Docker",
    detail: "Compose agents and container worlds",
  },
  {
    id: "model-route",
    label: "Model route",
    detail: "Gemini via Agent Command Center or Vertex",
  },
  {
    id: "isolation",
    label: "Isolation",
    detail: "World container only",
  },
];

export const ALK_CLOUD_ONLY: readonly string[] = [
  "Epochs",
  "Insights",
  "Shared run history",
];

export const ALK_DOC_LINKS: readonly AlkDocLink[] = [
  {
    id: "cli-reference",
    label: "ALK CLI reference",
    href: ALK_LOCAL_DOCS_URL,
  },
  {
    id: "framework-adapters",
    label: "Framework adapters",
    href: ALK_FRAMEWORKS_DOCS_URL,
  },
];

const safeSegment = (segment: string): string =>
  segment.replace(/[^A-Za-z0-9._-]/g, "");

export function alkRepoPath(
  repository?: string | null,
  subfolder?: string | null,
): string {
  const trimmed = (repository ?? "")
    .trim()
    .replace(/\.git$/i, "")
    .replace(/\/+$/, "");
  if (!trimmed) return DEFAULT_REPO_PATH;
  const name = safeSegment(trimmed.split("/").filter(Boolean).pop() ?? "");
  if (!name) return DEFAULT_REPO_PATH;
  // A monorepo agent lives in a subfolder; point ALK at it, not the repo root.
  const sub = (subfolder ?? "")
    .split("/")
    .map(safeSegment)
    .filter((segment) => segment && segment !== "." && segment !== "..");
  return [".", name, ...sub].join("/");
}

export function buildAlkInstallSnippet(
  path: string = DEFAULT_REPO_PATH,
  count: number = DEFAULT_RUN_COUNT,
): string {
  const resolvedPath = (path ?? "").trim() || DEFAULT_REPO_PATH;
  return [
    `pip install agent-learning-kit==${ALK_VERSION}`,
    "agent-learn doctor",
    `agent-learn harness auto --path ${resolvedPath} --count ${count} --telemetry offline`,
  ].join("\n");
}
