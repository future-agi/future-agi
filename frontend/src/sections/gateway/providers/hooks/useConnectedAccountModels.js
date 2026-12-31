import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { QueryClient, QueryClientContext } from "@tanstack/react-query";

import { paths } from "src/routes/paths";
import { extractQuotaWindows } from "../../utils/resetWindow";
import { providerBrandFor } from "../providerBrands";
import {
  POOL_MODELS_ROUTES_AVAILABLE,
  postPoolTestRun,
  useAccountPoolModels,
  useAccountPools,
} from "./useAccountPools";

// Connected Accounts as a model source anywhere in the app.
//
// `id` ("pool:<provider>/<model>") is a UI key only: no executor parses it.
// What goes on the wire is `modelId` (+ `provider`), which the AI Gateway
// matches against the caller's connected accounts.

export const CONNECTED_MODEL_PREFIX = "pool:";
export const CONNECTED_ACCOUNTS_MANAGE_PATH = paths.dashboard.gateway.accounts;
export const CONNECTED_ACCOUNTS_PLAYGROUND_PATH =
  paths.dashboard.gateway.playground;
export const DEFAULT_TEST_PROMPT =
  "Reply with one short sentence confirming which model you are.";
// The gateway's test run is a health probe: it refuses a longer prompt
// (poolTestMaxPromptChars, counted in UTF-8 bytes).
export const TEST_PROMPT_MAX = 64;
export const testPromptLength = (text) =>
  new TextEncoder().encode(String(text || "").trim()).length;
export const TEST_PROMPT_HELP = `Connectivity probe (up to ${TEST_PROMPT_MAX} characters). For full multi-turn chat, use Playground or an API key.`;
export const DEFAULT_STRATEGY = "cache_sticky_balanced";

const asArray = (v) => (Array.isArray(v) ? v : []);
const asObject = (v) =>
  v && typeof v === "object" && !Array.isArray(v) ? v : {};
const str = (v) => (typeof v === "string" ? v.trim() : "");
const num = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0);

export function providerLabelFor(provider) {
  const brand = providerBrandFor(provider);
  return brand?.label || brand?.shortName || provider || "Provider";
}

/** The bare model id without a leading "<provider>/" of that same provider. */
export function bareModelId(provider, modelId) {
  const id = str(modelId);
  const prov = str(provider).toLowerCase();
  const slash = id.indexOf("/");
  if (slash > 0 && id.slice(0, slash).toLowerCase() === prov) {
    return id.slice(slash + 1);
  }
  return id;
}

export function connectedModelKey(provider, modelId) {
  const prov = str(provider).toLowerCase();
  return `${CONNECTED_MODEL_PREFIX}${prov}/${bareModelId(prov, modelId)}`;
}

/** Parses "pool:<provider>/<model>" (model may itself contain "/"). */
export function parseConnectedModelKey(key) {
  const raw = str(key);
  if (!raw.startsWith(CONNECTED_MODEL_PREFIX)) return null;
  const rest = raw.slice(CONNECTED_MODEL_PREFIX.length);
  const slash = rest.indexOf("/");
  if (slash <= 0 || slash === rest.length - 1) return null;
  return {
    provider: rest.slice(0, slash).toLowerCase(),
    modelId: rest.slice(slash + 1),
  };
}

export function isConnectedModelKey(key) {
  return parseConnectedModelKey(key) !== null;
}

/** The accounts list from GET /agentcc/account-pools; [] for any other shape. */
export function normalizeConnectedAccounts(payload) {
  return asArray(asObject(payload).accounts)
    .filter((a) => a && typeof a === "object" && str(a.id) && str(a.provider))
    .map((a) => ({
      id: str(a.id),
      label: str(a.label) || str(a.id),
      provider: str(a.provider).toLowerCase(),
      providerLabel: providerLabelFor(str(a.provider).toLowerCase()),
      scope: str(a.scope),
      status: str(a.status) || "active",
      paused: Boolean(a.paused),
      authType: str(a.auth_type),
      keyFingerprint: str(a.key_fingerprint),
      quota: a.quota && typeof a.quota === "object" ? a.quota : null,
      models: asArray(a.models).filter(
        (m) => typeof m === "string" && m.trim(),
      ),
    }));
}

const headroomOf = (quota) =>
  quota.headroom_pct == null ? 100 : num(quota.headroom_pct);
const cooldownMs = (quota) => Date.parse(quota.cooldown_until) || 0;

// The quota of the account that would most likely serve the model: the one
// with the most headroom, else, when all are cooling, the first to recover.
function bestQuotaFor(accounts, provider, modelId) {
  const bare = bareModelId(provider, modelId);
  const serving = asArray(accounts).filter(
    (a) =>
      a &&
      !a.paused &&
      a.quota &&
      str(a.provider).toLowerCase() === provider &&
      asArray(a.models).some((m) => bareModelId(provider, m) === bare),
  );
  const ready = serving.filter((a) => a.status !== "cooling");
  const [best] = ready.length
    ? ready.sort((x, y) => headroomOf(y.quota) - headroomOf(x.quota))
    : serving.sort((x, y) => cooldownMs(x.quota) - cooldownMs(y.quota));
  return best?.quota || null;
}

/**
 * The pooled models from GET /agentcc/account-pools/models, falling back to
 * the models the accounts list declares. [] for any unexpected shape (HTML
 * from an SPA fallback, stubs, undefined). Providers are sorted by name; each
 * one's models keep the server's order, newest first.
 */
export function normalizeConnectedModels(
  modelsPayload,
  accounts = [],
  strategy = DEFAULT_STRATEGY,
) {
  const out = new Map();
  const add = (provider, modelId, extra = {}) => {
    const prov = str(provider).toLowerCase();
    const id = str(modelId);
    if (!prov || !id || id === "*") return;
    const key = connectedModelKey(prov, id);
    const prev = out.get(key);
    if (prev) {
      prev.accountCount = Math.max(prev.accountCount, extra.accountCount ?? 0);
      return;
    }
    out.set(key, {
      id: key,
      modelId: id,
      provider: prov,
      providerLabel: providerLabelFor(prov),
      displayName: bareModelId(prov, id),
      accountCount: extra.accountCount ?? 1,
      activeAccounts: extra.activeAccounts ?? extra.accountCount ?? 1,
      headroomPct: extra.headroomPct ?? null,
      // null when the server does not say whether the list was verified.
      modelsVerified: extra.modelsVerified ?? null,
      quota: extra.quota ?? bestQuotaFor(accounts, prov, id),
      strategy: strategy || DEFAULT_STRATEGY,
      isConnectedAccount: true,
    });
  };

  for (const m of asArray(asObject(modelsPayload).models)) {
    if (!m || typeof m !== "object") continue;
    add(m.provider, m.id, {
      accountCount: num(m.account_count) || 1,
      activeAccounts: num(m.active_accounts),
      headroomPct: m.headroom_pct == null ? null : num(m.headroom_pct),
      modelsVerified: m.models_verified,
      quota: m.quota,
    });
  }
  for (const a of asArray(accounts)) {
    if (!a || a.paused) continue;
    for (const m of asArray(a.models)) add(a.provider, m, { accountCount: 1 });
  }
  return [...out.values()].sort((x, y) =>
    x.providerLabel.localeCompare(y.providerLabel),
  );
}

export function groupConnectedModels(models) {
  const groups = new Map();
  for (const m of asArray(models)) {
    if (!groups.has(m.provider)) {
      groups.set(m.provider, {
        provider: m.provider,
        providerLabel: m.providerLabel,
        models: [],
      });
    }
    groups.get(m.provider).models.push(m);
  }
  return [...groups.values()];
}

/**
 * Models a single account exposes, as connected-model entries. An account
 * without a list of its own (none, or only "*") serves what was discovered.
 */
export function modelsForAccount(account, strategy = DEFAULT_STRATEGY) {
  if (!account) return [];
  const listed = asArray(account.models).filter((m) => str(m) && m !== "*");
  const models = listed.length ? listed : asArray(account.discovered_models);
  return normalizeConnectedModels(
    null,
    [{ ...account, models, paused: false }],
    strategy,
  );
}

export function connectedPlaygroundUrl(model, { prompt } = {}) {
  const params = new URLSearchParams();
  params.set(
    "connectedModel",
    connectedModelKey(model.provider, model.modelId),
  );
  if (prompt) params.set("prompt", prompt);
  return `${CONNECTED_ACCOUNTS_PLAYGROUND_PATH}?${params.toString()}`;
}

const UNAVAILABLE_MESSAGE =
  "This AI Gateway can't run Connected Account tests yet. Update the gateway to enable test runs.";

function failure(status, message, err) {
  const quota = err?.quota ?? null;
  return {
    status,
    reply: "",
    model: "",
    routedAccount: err?.routed_account || null,
    latencyMs: err?.latency_ms ?? null,
    cacheReadTokens: 0,
    usage: null,
    strategy: "",
    stickyHit: false,
    httpStatus: err?.statusCode ?? null,
    error: message,
    errorType:
      err?.provider_error_type ??
      err?.error_type ??
      err?.error?.code ??
      err?.type ??
      null,
    retryAfterSec:
      err?.retry_after_seconds ??
      err?.retry_after_sec ??
      err?.retry_after ??
      null,
    resetsAt:
      err?.resets_at ??
      quota?.cooldown_until ??
      extractQuotaWindows(quota).find((w) => w.resetsAt)?.resetsAt ??
      null,
    quota,
  };
}

/**
 * Sends one real chat completion through the caller's Connected Accounts
 * (POST /agentcc/account-pools/test → gateway /v1/account-pools/test). The
 * gateway picks the account with the workspace policy (cache-sticky balanced
 * by default) and fails over on 429. Never throws.
 *
 * status: "ok" | "no_account" | "unauthorized" | "unavailable" | "error"
 */
export async function testConnectedModel({
  provider,
  modelId,
  prompt,
  system,
  accountId,
  maxTokens,
  signal,
} = {}) {
  const text = str(prompt);
  if (!str(modelId) || !text) {
    return failure("error", "Pick a model and enter a prompt first.");
  }
  const body = {
    model: str(modelId),
    provider: str(provider).toLowerCase() || undefined,
    prompt: text,
    ...(str(system) ? { system: str(system) } : {}),
    ...(str(accountId) ? { account_id: str(accountId) } : {}),
    ...(maxTokens ? { max_tokens: maxTokens } : {}),
  };
  const started =
    typeof performance !== "undefined" ? performance.now() : Date.now();
  try {
    const res = await postPoolTestRun(body, { signal });
    const data = asObject(res?.data);
    // Anything but the gateway's own result (an SPA page, a catch-all stub)
    // is not a test result, however 200 it is.
    if (data.status !== "ok" || typeof data.reply !== "string") {
      return failure("unavailable", UNAVAILABLE_MESSAGE);
    }
    const usage = asObject(data.usage);
    const now =
      typeof performance !== "undefined" ? performance.now() : Date.now();
    return {
      status: "ok",
      reply: data.reply,
      model: str(data.model) || str(modelId),
      routedAccount: data.routed_account || null,
      latencyMs: data.latency_ms ?? Math.round(now - started),
      cacheReadTokens: num(data.cache_read_tokens ?? usage.cache_read_tokens),
      usage: {
        promptTokens: num(usage.prompt_tokens),
        completionTokens: num(usage.completion_tokens),
        totalTokens: num(usage.total_tokens),
        cacheReadTokens: num(usage.cache_read_tokens),
        cacheWriteTokens: num(usage.cache_write_tokens),
      },
      strategy: str(data.strategy) || DEFAULT_STRATEGY,
      stickyHit: Boolean(data.sticky_account_hit),
      finishReason: str(data.finish_reason),
      httpStatus: 200,
      error: null,
    };
  } catch (err) {
    const code = err?.statusCode;
    const message = str(err?.error?.message) || str(err?.message);
    if (
      err?.transportCode === "ERR_CANCELED" ||
      err?.name === "CanceledError"
    ) {
      return failure("error", "Test cancelled.", err);
    }
    if (code === 404 || code === 405 || code === 501) {
      return failure("unavailable", UNAVAILABLE_MESSAGE, err);
    }
    if (code === 409 || err?.error?.code === "no_eligible_account") {
      return failure(
        "no_account",
        message || "No connected account can serve this model right now.",
        err,
      );
    }
    if (code === 401 || code === 403) {
      return failure(
        "unauthorized",
        "The AI Gateway refused this request. Sign in again or check the workspace gateway key.",
        err,
      );
    }
    return failure("error", message || "The test run failed.", err);
  }
}

/**
 * Connected Accounts and the models they unlock, for any model picker.
 * Silent and best-effort: unauthenticated or missing gateways give empty
 * lists, never errors, toasts, or logouts. Safe to call outside a
 * QueryClientProvider (returns empty lists).
 */
// useQuery throws without a client even when disabled. Outside a
// QueryClientProvider (isolated component tests, embeds) the hooks get this
// inert client and stay disabled, so nothing is fetched.
const INERT_CLIENT = new QueryClient();

export default function useConnectedAccountModels({ enabled = true } = {}) {
  const client = useContext(QueryClientContext);
  const active = Boolean(enabled && client);
  const queryClient = client || INERT_CLIENT;
  const poolsQuery = useAccountPools({
    enabled: active,
    silent: true,
    queryClient,
  });
  const modelsQuery = useAccountPoolModels({
    enabled: active && POOL_MODELS_ROUTES_AVAILABLE,
    silent: true,
    queryClient,
  });

  const poolsData = poolsQuery.data;
  const modelsData = modelsQuery.data;

  return useMemo(() => {
    const connectedAccounts = normalizeConnectedAccounts(poolsData);
    const strategy =
      str(asObject(asObject(poolsData).policy).strategy) ||
      str(asObject(asObject(poolsData).health).default_strategy) ||
      DEFAULT_STRATEGY;
    const usable = connectedAccounts.filter((a) => !a.paused);
    const connectedModels = normalizeConnectedModels(
      modelsData,
      usable,
      strategy,
    );
    return {
      connectedAccounts,
      connectedModels,
      groupedByProvider: groupConnectedModels(connectedModels),
      strategy,
      isLoading: active && (poolsQuery.isLoading || modelsQuery.isLoading),
      hasConnectedAccounts: connectedAccounts.length > 0,
      testConnectedModel,
    };
  }, [
    poolsData,
    modelsData,
    active,
    poolsQuery.isLoading,
    modelsQuery.isLoading,
  ]);
}

/**
 * One user-started test run at a time, cancelled on unmount or reset.
 * Never auto-runs: call run() from a click.
 */
export function useConnectedTestRun() {
  const [state, setState] = useState({ running: false, result: null });
  const controller = useRef(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      controller.current?.abort();
    };
  }, []);

  const run = useCallback(async (args) => {
    controller.current?.abort();
    const ctl =
      typeof AbortController !== "undefined" ? new AbortController() : null;
    controller.current = ctl;
    setState({ running: true, result: null });
    const result = await testConnectedModel({ ...args, signal: ctl?.signal });
    if (mounted.current && controller.current === ctl) {
      setState({ running: false, result });
    }
    return result;
  }, []);

  const reset = useCallback(() => {
    controller.current?.abort();
    controller.current = null;
    setState({ running: false, result: null });
  }, []);

  return { ...state, run, reset };
}
