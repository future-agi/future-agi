import type { AgentVersionListResponseApi } from "src/generated/api-contracts/api.schemas";

export interface WorldSuite {
  id: string;
  name: string;
  scenario_count: number;
}

export interface BenchmarkRelease {
  isLocked?: boolean;
  benchmarkName?: string | null;
  graderKind?: string | null;
  graderLabel?: string | null;
  repeats?: number | null;
  metricName?: string | null;
}

/** The image a private environment was built from. */
export interface ContainerImage {
  digest?: string | null;
  imageRef?: string | null;
  inspectedAt?: string | null;
  runtime?: string | null;
}

/** A ready environment, as `readyEnvironmentFrom` makes it from a release. */
export interface ReadyWorld {
  id: string;
  name: string;
  type?: string;
  tagline?: string;
  copyOf?: string | null;
  digest: string;
  releaseName: string;
  versionNumber?: number | null;
  /** Null when the release was sealed without its rows counted. */
  recordCount?: number | null;
  scenarioCount: number;
  records: Record<string, number>;
  toolList: { name: string; description?: string; mutates_state?: boolean }[];
  rules: { id: string; text: string }[];
  apps: {
    capability: string;
    label: string;
    server?: string;
    tools: string[];
    records: number;
  }[];
  exampleRequests: string[];
  suite: WorldSuite;
  lock?: { train: number; test: number } | null;
  benchmarkRelease?: BenchmarkRelease | null;
  containerImage?: ContainerImage | null;
  release?: { name?: string; suites?: WorldSuite[] } | null;
}

export type WorldModality = "voice" | "text";

/** Each world tool and the agent's tool that does its job, or null. */
export type ToolPairing = Record<string, string | null>;

export interface AgentFit {
  rows: { world: string; agent: string | null }[];
  agent_tools?: unknown[] | null;
  total: number;
  unmeasured: unknown[];
  requires_mapping_review?: boolean;
}

export type AgentVersion = Pick<
  AgentVersionListResponseApi,
  "id" | "version_name" | "version_name_display"
>;
