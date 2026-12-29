/**
 * The two ways a repository can be connected. The server takes the way as a
 * word of its own and refuses a request without it. With the GitHub App the
 * repository is named by ids that only the server hands out: `picked` is one of
 * its list. A source that is there keeps its repository.
 */
export function githubSourceBody(source, { repo, branch, path, picked }) {
  const place = {
    branch: branch.trim(),
    ...(path.trim() ? { path: path.trim() } : {}),
  };
  if (source?.connected && source.mode === "app")
    return {
      mode: "app",
      installationId: source.installationId,
      repositoryId: source.repositoryId,
      ...place,
    };
  if (picked && !source?.connected)
    return {
      mode: "app",
      installationId: picked.installationId,
      repositoryId: picked.id,
      ...place,
    };
  return { mode: "public-webhook", repo: repo.trim(), ...place };
}

export const isAppSource = (source) =>
  Boolean(source?.connected) && source.mode === "app";

export const NO_GITHUB_APP =
  "This server has no GitHub App, so only a public repository can be connected. The person who runs the server can set one up.";
export const NO_GITHUB_ACCOUNT =
  "No GitHub account is open to this workspace yet. The GitHub App has to be installed on the account and then given to this workspace. This app has no page for that yet: ask the person who runs your Omega server, or Future AGI support.";
/** A source of the App cannot be changed in place, only connected anew. */
const CONNECTED_ALREADY =
  "The server does not change a repository that is connected through the GitHub App, or another deployment of this workspace deploys the same branch and subdirectory. To use another branch or subdirectory here, disconnect the repository first and connect it again.";

const BUSY = "Try again in a few minutes.";
const REASONS = {
  repo_not_public:
    "GitHub shows no public repository with this name. Check the name. A private repository is connected through the GitHub App.",
  repo_not_accessible: "The GitHub App has no access to this repository.",
  github_installation_not_found:
    "This GitHub account is no longer open to this workspace. Choose another one, or ask who gave it to the workspace.",
  github_unavailable: `GitHub did not answer. ${BUSY}`,
  rate_limited:
    "GitHub was asked too often in a short time. Try again in a minute.",
  branch_not_found: "This repository has no branch with this name.",
  path_not_found: "This branch has no such subdirectory.",
  source_conflict:
    "Another deployment of this workspace deploys the same branch and subdirectory.",
  bundle_too_large:
    "The files of this branch are larger than a deployment may be. Name the subdirectory with the project.",
  github_rate_limited: `GitHub is limiting requests. ${BUSY}`,
  egress_refused: `GitHub could not be read from this server. ${BUSY}`,
  failed:
    "The server could not read a project there. It has to be an Omega or LangGraph project at the top of the branch, or in the subdirectory you name. If it is one, try again in a few minutes.",
};

/**
 * Why a repository was not connected. The server says it as a bare code; a
 * message in words is shown as it is.
 */
export const githubSourceProblem = (error, source = null) =>
  (error?.code === "source_conflict" &&
    isAppSource(source) &&
    CONNECTED_ALREADY) ||
  (Object.hasOwn(REASONS, error?.code ?? "") && REASONS[error.code]) ||
  error?.message ||
  "The repository could not be connected.";
