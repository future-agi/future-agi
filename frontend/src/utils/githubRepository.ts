const GITHUB_URL_PATTERN =
  /^(?:https?:\/\/)?(?:www\.)?github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+?)(?:\/tree\/(.+?))?(?:\/)?$/;

export interface GitHubRepository {
  repository: string;
  ref?: string;
}

/**
 * Parse a GitHub repository input which may be:
 * - "owner/repo"
 * - "https://github.com/owner/repo"
 * - "https://github.com/owner/repo/tree/main"
 * - "https://github.com/owner/repo/tree/feature/branch"
 *
 * Returns { repository, ref } or null when unparseable.
 */
export function parseGitHubInput(
  input?: string | null,
): GitHubRepository | null {
  const trimmed = (input || "").trim();
  if (!trimmed) return null;

  // Direct owner/repo format
  if (/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(trimmed)) {
    return { repository: trimmed, ref: undefined };
  }

  const match = trimmed.match(GITHUB_URL_PATTERN);
  if (!match) return null;
  return {
    repository: match[1],
    ref: match[2] || undefined,
  };
}
