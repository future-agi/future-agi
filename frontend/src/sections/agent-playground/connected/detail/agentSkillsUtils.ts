export interface LibrarySkillSelector {
  label?: string;
  version_id?: string;
}

export interface AgentLibrarySkill {
  id: string;
  skillId: string;
  skillName: string;
  skillDescription: string;
  selector: LibrarySkillSelector;
  selectorKind: "label" | "version";
  label: string | null;
  resolvedVersionId: string | null;
  resolvedVersionNumber: number | null;
  display: string;
  attachedAt: string | null;
}

export interface AgentSourceSnapshot {
  kind?: string | null;
  repository?: string | null;
  ref?: string | null;
  subpath?: string | null;
  commit_sha?: string | null;
}

export interface SkillsAgentSummary {
  id: string;
  name: string;
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
  activeVersionId?: string | null;
  activeVersionNumber?: number | null;
  managedByEnvironment?: boolean;
  observabilityEnabled?: boolean;
  observeProject?: {
    id: string;
    name: string;
    hasTraces?: boolean | null;
  } | null;
}

export interface SkillsVersionSummary {
  id: string;
  number: number;
  label?: string;
  isActive?: boolean;
  isDraft?: boolean;
  source?: AgentSourceSnapshot | null;
  librarySkills?: AgentLibrarySkill[];
}

export interface CodeTreeFileEntry {
  path: string;
  size?: number;
  kind?: string;
}

export interface RepoSkillFolder {
  key: string;
  name: string;
  folder: string;
  skillMdPath: string;
}

export interface GithubImportSeed {
  url: string;
  path: string;
  ref: string;
}

export interface RuntimeAgentSkillRow {
  skillId?: string | null;
  skillName?: string | null;
  version?: number | null;
  loads?: number | null;
  traces?: number | null;
  count?: number | null;
}

export interface RuntimeObservedMatch {
  observed: boolean;
  loadedVersion: number | null;
  loadCount: number | null;
}

const SUPPORTED_SOURCES = new Set(["github", "archive"]);
const UNSUPPORTED_SOURCES = new Set([
  "vapi",
  "retell",
  "livekit",
  "phone",
  "remote",
  "endpoint",
  "mcp",
  "provider",
]);

export function isLibrarySkillsSupported(
  agent:
    | Pick<SkillsAgentSummary, "agentKind" | "source" | "provider">
    | null
    | undefined,
  version?: Pick<SkillsVersionSummary, "source"> | null,
): boolean {
  const versionKind = String(version?.source?.kind || "").toLowerCase();
  if (versionKind) {
    return SUPPORTED_SOURCES.has(versionKind);
  }
  const agentSource = String(agent?.source || "").toLowerCase();
  if (agentSource) {
    if (SUPPORTED_SOURCES.has(agentSource)) return true;
    if (UNSUPPORTED_SOURCES.has(agentSource)) return false;
  }
  const provider = String(agent?.provider || "").toLowerCase();
  if (provider && UNSUPPORTED_SOURCES.has(provider)) {
    return false;
  }
  return agent?.agentKind === "source";
}

export function extractRepoSkillFolders(
  files: CodeTreeFileEntry[] | null | undefined,
): RepoSkillFolder[] {
  if (!Array.isArray(files) || files.length === 0) return [];
  const seen = new Set<string>();
  const folders: RepoSkillFolder[] = [];
  for (const entry of files) {
    const rawPath = String(entry?.path || "").replace(/^\/+/, "");
    if (!rawPath) continue;
    const isRoot = rawPath === "SKILL.md";
    const isNested = rawPath.endsWith("/SKILL.md");
    if (!isRoot && !isNested) continue;
    const folder = isRoot ? "" : rawPath.slice(0, -"/SKILL.md".length);
    if (seen.has(folder)) continue;
    seen.add(folder);
    const segments = folder ? folder.split("/").filter(Boolean) : [];
    const name =
      segments.length > 0 ? segments[segments.length - 1] : "Repository root";
    folders.push({
      key: rawPath,
      name,
      folder,
      skillMdPath: rawPath,
    });
  }
  return folders.sort((a, b) => a.folder.localeCompare(b.folder));
}

export function buildGithubImportSource(
  versionSource: AgentSourceSnapshot | null | undefined,
  folder: string,
): GithubImportSeed | undefined {
  if (
    !versionSource ||
    versionSource.kind !== "github" ||
    !versionSource.repository
  ) {
    return undefined;
  }
  const repo = String(versionSource.repository).replace(/^\/+|\/+$/g, "");
  if (!repo) return undefined;
  const baseSubpath = String(versionSource.subpath || "").replace(
    /^\/+|\/+$/g,
    "",
  );
  const cleanFolder = String(folder || "").replace(/^\/+|\/+$/g, "");
  const combinedPath = [baseSubpath, cleanFolder].filter(Boolean).join("/");
  return {
    url: `https://github.com/${repo}`,
    path: combinedPath,
    ref: String(versionSource.ref || ""),
  };
}

export function matchRuntimeSkillObserved(
  skill: Pick<AgentLibrarySkill, "skillId" | "skillName">,
  rows: RuntimeAgentSkillRow[] | null | undefined,
): RuntimeObservedMatch {
  if (!Array.isArray(rows) || rows.length === 0) {
    return { observed: false, loadedVersion: null, loadCount: null };
  }
  const matched = rows.filter(
    (row) =>
      (row.skillId && row.skillId === skill.skillId) ||
      (row.skillName && row.skillName === skill.skillName),
  );
  if (matched.length === 0) {
    return { observed: false, loadedVersion: null, loadCount: null };
  }
  let total = 0;
  let hasCount = false;
  let latestVersion: number | null = null;
  for (const row of matched) {
    const count = row.loads ?? row.traces ?? row.count;
    if (typeof count === "number" && Number.isFinite(count)) {
      total += count;
      hasCount = true;
    }
    if (typeof row.version === "number" && Number.isFinite(row.version)) {
      latestVersion =
        latestVersion === null
          ? row.version
          : Math.max(latestVersion, row.version);
    }
  }
  if (hasCount && total <= 0) {
    return { observed: false, loadedVersion: latestVersion, loadCount: 0 };
  }
  return {
    observed: true,
    loadedVersion: latestVersion,
    loadCount: hasCount ? total : null,
  };
}
