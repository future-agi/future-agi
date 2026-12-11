import { paths } from "src/routes/paths";

export const RETURN_TO_ISSUE_KEY = "fagi:epoch:returnToIssue";

export interface ReturnToIssueContext {
  clusterId: string;
  projectId?: string | null;
  title?: string | null;
}

export function saveReturnToIssue(context: ReturnToIssueContext): void {
  if (!context.clusterId) return;
  try {
    window.sessionStorage.setItem(
      RETURN_TO_ISSUE_KEY,
      JSON.stringify({
        clusterId: context.clusterId,
        projectId: context.projectId ?? null,
        title: context.title ?? null,
      }),
    );
  } catch {
    // Storage unavailable (private mode or blocked): continue without return context.
  }
}

export function readReturnToIssue(): ReturnToIssueContext | null {
  try {
    const raw = window.sessionStorage.getItem(RETURN_TO_ISSUE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<ReturnToIssueContext> | null;
    if (!parsed || typeof parsed.clusterId !== "string" || !parsed.clusterId) {
      return null;
    }
    return {
      clusterId: parsed.clusterId,
      projectId: typeof parsed.projectId === "string" ? parsed.projectId : null,
      title: typeof parsed.title === "string" ? parsed.title : null,
    };
  } catch {
    return null;
  }
}

export function clearReturnToIssue(): void {
  try {
    window.sessionStorage.removeItem(RETURN_TO_ISSUE_KEY);
  } catch {
    // Storage unavailable: nothing to clear.
  }
}

export function buildEnvironmentReturnHref(
  clusterId: string,
  projectId?: string | null,
): string {
  const params = new URLSearchParams();
  params.set("returnToIssue", clusterId);
  if (projectId) params.set("returnProjectId", projectId);
  return `${paths.dashboard.simulate.environments.root}?${params.toString()}`;
}

export function continueFixingHref(clusterId: string): string {
  return `${paths.dashboard.errorFeed.detail(clusterId)}?openEpoch=1`;
}
