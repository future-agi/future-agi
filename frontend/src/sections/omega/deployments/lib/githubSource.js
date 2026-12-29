/**
 * The two ways a repository can be connected. The server takes the way as a
 * word of its own and refuses a request without it. With the GitHub App the
 * repository is named by ids that only the server hands out, so a page can
 * change the branch and the folder of such a source, not the repository.
 */
export function githubSourceBody(source, { repo, branch, path }) {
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
  return { mode: "public-webhook", repo: repo.trim(), ...place };
}

const BUSY = "Try again in a few minutes.";
const REASONS = {
  repo_not_public:
    "GitHub shows no public repository with this name. Check the name. A private repository cannot be connected here.",
  repo_not_accessible: "The GitHub App has no access to this repository.",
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
export const githubSourceProblem = (error) =>
  (Object.hasOwn(REASONS, error?.code ?? "") && REASONS[error.code]) ||
  error?.message ||
  "The repository could not be connected.";
