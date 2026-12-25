/**
 * Build a lookup from simulation agent id to its linked observability project.
 * Reads snake_case keys returned by /tracer/dashboard/simulation-agents/ with
 * camelCase fallback for existing fixtures.
 */
export function buildSimAgentObsMap(simulationAgents = []) {
  const map = {};
  (simulationAgents || []).forEach((agent) => {
    if (!agent?.id) return;
    const projectId =
      agent.observability_project_id || agent.observabilityProjectId;
    if (!projectId) return;
    map[agent.id] = {
      projectId,
      projectName:
        agent.observability_project_name || agent.observabilityProjectName,
      agentName: agent.name,
    };
  });
  return map;
}
