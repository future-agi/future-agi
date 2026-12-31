type Id = string | number | null | undefined;
type Params = Record<string, unknown>;

export interface AgentDefinitionPageParams {
  page: number;
  pageSize: number;
  search: string;
}

export const agentKeys = {
  definitionPages: ["agentDefinitions"] as const,
  definitionPage: (params: AgentDefinitionPageParams) =>
    ["agentDefinitions", params] as const,
  allDefinitions: ["agents", "all-definitions"] as const,
  connected: ["agents", "connected"] as const,
  details: ["agents", "detail"] as const,
  detail: (agentId: Id) => ["agents", "detail", agentId] as const,
  allRuns: ["agents", "runs"] as const,
  runs: (agentId: Id) => ["agents", "runs", agentId] as const,
  allEnvironments: ["agents", "environments"] as const,
  environments: (agentId: Id) => ["agents", "environments", agentId] as const,
  allVersionLists: ["agent-definition-versions"] as const,
  versionList: (agentId: Id) => ["agent-definition-versions", agentId] as const,
  // Every read of one of the agent's versions starts with this.
  allVersionReads: ["agents", "version"] as const,
  versionReads: (agentId: Id) => ["agents", "version", agentId] as const,
  version: (agentId: Id, versionId: Id) =>
    ["agents", "version", agentId, versionId] as const,
  versionValues: (agentId: Id, versionId: Id) =>
    ["agents", "version", agentId, versionId, "values"] as const,
  storedAgents: (agentId: Id) => ["agents", "stored-agent", agentId] as const,
  storedAgent: (agentId: Id, versionId: Id) =>
    ["agents", "stored-agent", agentId, versionId] as const,
  allBuildPreflights: ["agents", "build-preflight"] as const,
  buildPreflights: (agentId: Id) =>
    ["agents", "build-preflight", agentId] as const,
  buildPreflight: (agentId: Id, versionId: Id) =>
    ["agents", "build-preflight", agentId, versionId ?? null] as const,
  testAnalytics: (agentId: Id, versionId: Id) =>
    ["agents", "test-analytics", agentId, versionId] as const,
  codeSkillFiles: (
    agentId: Id,
    versionId: Id,
    folder: string,
    entries: readonly unknown[],
  ) =>
    [
      "agents",
      "code",
      "skill-files",
      agentId,
      versionId,
      folder,
      entries,
    ] as const,
};

export const callLogKeys = {
  lists: (module: string, id: Id) => ["callLogs", module, id] as const,
  // The call drawer reads the page size and the params by position.
  projectPage: (
    module: string,
    id: Id,
    pageLimit: number,
    params: Params | undefined,
    page: number,
    revision: number,
  ) => ["callLogs", module, id, pageLimit, params, page, revision] as const,
  versionPage: (
    module: string,
    id: Id,
    version: Id,
    pageLimit: number,
    params: Params | undefined,
    page: number,
  ) => ["callLogs", module, id, version, pageLimit, params, page] as const,
  callExecution: (callExecutionId: Id) =>
    ["callExecutionDetail", callExecutionId] as const,
  voiceCall: (traceId: Id, projectId?: Id, expectedSpanId?: Id) => {
    if (expectedSpanId)
      return ["voiceCallDetail", traceId, projectId, expectedSpanId] as const;
    if (projectId) return ["voiceCallDetail", traceId, projectId] as const;
    return ["voiceCallDetail", traceId] as const;
  },
  projectProvider: (projectId: Id) =>
    ["observabilityProvider", projectId] as const,
};
