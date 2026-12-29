import type { RunVersionLabelApi } from "src/generated/api-contracts/api.schemas";

// Formats a run's agent version label, appending GitHub branch @ short SHA when present
// (e.g. "v8 · main @ b2ca42d"). Returns null when neither pinned nor fallback label exists.
export function formatAgentVersionLabel(
  pinned: RunVersionLabelApi | null | undefined,
  fallback?: string | null,
): string | null {
  const base = pinned?.label ?? fallback ?? null;
  const ref = pinned?.git_ref?.trim() || null;
  const sha = pinned?.commit_sha?.trim()
    ? pinned.commit_sha.trim().slice(0, 7)
    : null;
  const git = ref && sha ? `${ref} @ ${sha}` : ref || sha;
  const parts = [base, git].filter(Boolean);
  return parts.length ? parts.join(" · ") : null;
}
