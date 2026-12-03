export interface LinkedAgentRef {
  id: string;
  name: string;
}

export interface ConnectedAgentRow {
  id: string;
  name: string;
  source?: string | null;
  agentKind?: string | null;
  observeProject?: { id: string; name: string } | null;
}

export interface RankedAgentRow {
  agent: ConnectedAgentRow;
  score: number;
  matchReason: string | null;
}

const STOP_WORDS = new Set(["agent", "project", "app", "bot", "prod", "dev"]);

const tokenize = (value: string): string[] =>
  String(value || "")
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter(Boolean);

const meaningfulTokens = (tokens: string[]): string[] => {
  const filtered = tokens.filter(
    (token) => token.length >= 2 && !STOP_WORDS.has(token),
  );
  return filtered.length ? filtered : tokens;
};

/**
 * Rank workspace agents for a tracing project so name matches surface first
 * and unlinked agents rank ahead of agents already linked elsewhere.
 */
export function rankAgentsForProject(
  agents: ConnectedAgentRow[],
  projectName: string,
): RankedAgentRow[] {
  const projectTokens = tokenize(projectName);
  const projectNormalized = projectTokens.join(" ");
  const projectMeaningful = new Set(meaningfulTokens(projectTokens));

  return agents
    .map((agent, index) => {
      const agentTokens = tokenize(agent.name);
      const agentNormalized = agentTokens.join(" ");

      let score = 0;
      let matchReason: string | null = null;

      if (projectNormalized && agentNormalized) {
        if (agentNormalized === projectNormalized) {
          score = 3;
          matchReason = "Matches project name";
        } else if (
          projectNormalized.length >= 3 &&
          agentNormalized.length >= 3 &&
          (agentNormalized.includes(projectNormalized) ||
            projectNormalized.includes(agentNormalized))
        ) {
          score = 2;
          matchReason = "Similar name";
        } else {
          const overlap = meaningfulTokens(agentTokens).filter((token) =>
            projectMeaningful.has(token),
          ).length;
          if (overlap > 0) {
            score = 1;
            matchReason = "Similar name";
          }
        }
      }

      return { agent, score, matchReason, index };
    })
    .sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score;
      const aLinked = a.agent.observeProject ? 1 : 0;
      const bLinked = b.agent.observeProject ? 1 : 0;
      if (aLinked !== bLinked) return aLinked - bLinked;
      return a.index - b.index;
    })
    .map(({ agent, score, matchReason }) => ({ agent, score, matchReason }));
}
