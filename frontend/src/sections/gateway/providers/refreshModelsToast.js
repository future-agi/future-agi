// One place that turns a POST /account-pools/models/refresh answer into the
// toast both "Refresh Models" surfaces show (Connected Accounts panel and the
// Models catalog strip), so they never disagree. Only a live models call that
// succeeded may read as a sync: a static default list (Codex) is "not synced",
// and a refresh where nothing was fetched never says success.

export const EMPTY_WORKSPACE_MESSAGE =
  "No connected OAuth subscriptions to sync models from";
export const NOTHING_MANAGEABLE_MESSAGE =
  "Nothing refreshed: you can refresh only accounts you manage";

const plural = (n, one, many) => (n === 1 ? one : many);
const count = (value) =>
  typeof value === "number" && Number.isFinite(value) && value > 0 ? value : 0;

/**
 * @param {object} res the refresh response
 * @param {object} [opts]
 * @param {number} [opts.fallbackProviderCount] connected providers known to the caller, used when
 *   the response has no connected_provider_count
 * @param {boolean} [opts.hasVisibleAccounts] the caller can see connected accounts (or their models)
 * @returns {{message: string, variant: "success"|"warning"|"error"|"info"}}
 */
export function refreshModelsToast(res, opts = {}) {
  const liveSynced = count(res?.live_synced);
  const liveFailed = count(res?.live_failed);
  const staticCount = count(res?.static_fallback_count);
  const skippedCount = count(res?.skipped_count);
  const liveModelCount = count(res?.live_model_count);
  const providerCount =
    typeof res?.connected_provider_count === "number"
      ? count(res.connected_provider_count)
      : count(opts.fallbackProviderCount);
  const providersText =
    providerCount > 0
      ? ` across ${providerCount} ${plural(providerCount, "provider", "providers")}`
      : "";
  const firstErr = res?.errors?.[0]?.error;
  const errText = firstErr ? `: ${firstErr}` : "";

  if (liveSynced > 0 && liveFailed > 0) {
    return {
      message: `Refreshed ${liveModelCount} live ${plural(liveModelCount, "model", "models")}${providersText} (${liveFailed} account sync failed${errText})`,
      variant: "warning",
    };
  }
  if (liveSynced > 0) {
    return {
      message: `Model list refreshed (${liveModelCount} live ${plural(liveModelCount, "model", "models")}${providersText})`,
      variant: "success",
    };
  }
  if (liveFailed > 0) {
    return {
      message: `Model sync failed for ${liveFailed} ${plural(liveFailed, "account", "accounts")}${errText}`,
      variant: "error",
    };
  }
  if (staticCount > 0) {
    return {
      message: `Using default list, not synced (${staticCount} ${plural(staticCount, "model", "models")}${providersText})`,
      variant: "info",
    };
  }
  if (skippedCount > 0 || providerCount > 0 || opts.hasVisibleAccounts) {
    return { message: NOTHING_MANAGEABLE_MESSAGE, variant: "info" };
  }
  return { message: EMPTY_WORKSPACE_MESSAGE, variant: "info" };
}

/**
 * Mirrors the gateway CanMutate rule (agentcc-gateway/internal/accountpool/router.go):
 * an admin manages workspace-pool accounts and their own personal ones; anyone
 * else manages only their own personal accounts. The server stays authoritative.
 */
export function canManagePoolAccount(account, { userId, isAdmin } = {}) {
  if (!account) return false;
  const scope =
    account.scope === "workspace" || account.scope === "workspace_pool"
      ? "workspace_pool"
      : account.scope;
  const owns =
    userId != null &&
    String(userId) !== "" &&
    account.owner_user_id != null &&
    String(account.owner_user_id) === String(userId);
  if (isAdmin && scope === "workspace_pool") return true;
  return scope === "personal" && owns;
}
