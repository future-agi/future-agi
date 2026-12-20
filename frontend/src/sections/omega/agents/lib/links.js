import { paths } from "src/routes/paths";

/** The registry's two sources, as the record path names them. */
export const AGENT_SOURCE = Object.freeze({ hosted: "hosted", local: "local" });

export const isAgentSource = (value) =>
  value === AGENT_SOURCE.hosted || value === AGENT_SOURCE.local;

export const agentsPath = () => paths.dashboard.deployments.agents.root;

export const agentPath = (source, id) =>
  paths.dashboard.deployments.agents.detail(source, id);

/** The Studio tab: its connect screen when no server is connected. */
export const studioConnectPath = () => paths.dashboard.studio;

/** The page that starts a hosted deployment (the empty list's action). */
export const newDeploymentPath = () => paths.dashboard.deployments.new;

/** A hosted deployment's page, only for a real deployment id. */
export const HOSTED_DEPLOYMENT_ID = /^dep-[0-9a-f]{16}$/;

export const hostedDeploymentPath = (deployment) =>
  typeof deployment === "string" && HOSTED_DEPLOYMENT_ID.test(deployment)
    ? `${paths.dashboard.deployments.root}/${deployment}`
    : null;

/** An Observe project's traces (an "observe" environment, D6). */
export const observeProjectPath = (projectId) =>
  typeof projectId === "string" && projectId
    ? `${paths.dashboard.observe}/${encodeURIComponent(projectId)}`
    : null;
