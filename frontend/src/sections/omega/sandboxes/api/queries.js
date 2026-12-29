import { useEffect, useRef, useState } from "react";
import {
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
} from "../lib/routeCapabilities";
import {
  CancelledError,
  isCancelledError,
  onlineManager,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import { useWorkspace } from "src/contexts/WorkspaceContext";
import { OMEGA_STATE } from "src/sections/omega/shared";

import { withActorWords } from "../lib/actors";
import {
  canUseCustomLimits,
  chooseSize,
  CUSTOM_SIZE,
  extraImages,
  initialForm,
  LIMIT_FIELDS,
  sizeRank,
  validateForm,
} from "../lib/createForm";
import { NO_POLICY } from "../lib/networkPolicy";
import { SANDBOXES_UNAVAILABLE, isSandboxMachineDown } from "../lib/offerCopy";
import { runningLimitOf } from "../lib/runningLimit";
import {
  buildSettingsPayload,
  offeredIds,
  reconcileDefaults,
  refusedItems,
  settingsCanOffer,
  settingsFormFrom,
  sizeChoices,
  storedCount,
  templateChoices,
  validateSettings,
} from "../lib/settingsForm";
import { useSandboxesApi } from "./SandboxesApiContext";

/**
 * React Query bindings for the Sandboxes tab. Every key starts with the
 * selected workspace, so switching workspace can never show another tenant's
 * cached rows.
 */
const LIST_POLL_MS = 15_000;
const DETAIL_POLL_MS = 10_000;

export function useScope() {
  const { currentWorkspaceId } = useWorkspace();
  return currentWorkspaceId ?? "none";
}

export const sandboxKeys = {
  all: (scope) => ["omega-sandboxes", scope],
  list: (scope) => ["omega-sandboxes", scope, "list"],
  one: (scope, id) => ["omega-sandboxes", scope, "sandbox", id],
  sub: (scope, id, part, ...rest) => [
    "omega-sandboxes",
    scope,
    "sandbox",
    id,
    part,
    ...rest,
  ],
  environments: (scope) => ["omega-sandboxes", scope, "environments"],
  settings: (scope) => ["omega-sandboxes", scope, "settings"],
};

/**
 * A one-off 401 means that one assertion was not accepted; every attempt mints
 * a fresh one, so asking once more is safe (a truly ended session fails at the
 * mint as signed-out instead). A 403, a missing sandbox or a deployment with
 * sandboxes switched off will not change by asking again.
 */
export function isTransient(error) {
  if (error?.state === OMEGA_STATE.REFUSED) return error.status === 401;
  return (
    error?.state === OMEGA_STATE.UNAVAILABLE &&
    error.code !== SANDBOXES_UNAVAILABLE
  );
}

/**
 * Reads are also asked again when the sandbox machine could not be reached or
 * did not answer properly: it may answer next time, and a read changes nothing.
 */
const retry = (count, error) =>
  !error?.signInExpired &&
  !isRouteRefusedByGateway(error) &&
  (isTransient(error) || isSandboxMachineDown(error)) &&
  count < (error.status === 401 ? 1 : 2);

/** A fresh Idempotency-Key for one user action. */
export function newIdempotencyKey() {
  const random =
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  return `fa-sbx-${random}`;
}

export function pollIntervalUnlessGatewayRefused(intervalMs, enabled = true) {
  return (query) => {
    if (!enabled) return false;
    if (isRouteRefusedByGateway(query?.state?.error)) return false;
    return intervalMs;
  };
}

const COMMANDS_POLL_MS = 5_000;

/**
 * The commands that a sandbox keeps, on a server with backgroundCommands. They
 * are read again until each of them has ended; `shown` is followed anyway.
 */
export function useKeptCommands(id, { shown, enabled }) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "commands"),
    queryFn: () => api.listCommands(id),
    enabled,
    retry,
    refetchInterval: ({ state }) =>
      (state.data ?? []).some(
        (one) => one.state === "running" && one.execId !== shown,
      ) && COMMANDS_POLL_MS,
  });
}

/** A refusal that stands: not a sign-in to renew, a slow line or a crowd. */
const isRefusedForGood = ({ status } = {}) =>
  status >= 400 && status < 500 && ![401, 408, 429].includes(status);

/**
 * Whether commands go on without the page, and those that the sandbox keeps
 * -> { keeps, commands }. The caps say so; but where the list of them is
 * refused, nobody could find one again, so there each is streamed.
 */
export function useKeeping(sandbox, caps, shown) {
  const isOffered =
    isSandboxRouteEnabled(caps, "backgroundCommands") &&
    !sandbox.readOnly &&
    sandbox.state !== "destroyed";
  const { data, error } = useKeptCommands(sandbox.id, {
    shown,
    enabled: isOffered,
  });
  return {
    keeps: isOffered && !isRefusedForGood(error ?? undefined),
    commands: data,
  };
}

export function useSandboxList({ recovery = false } = {}) {
  const api = useSandboxesApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  return useQuery({
    ...sandboxReadOptions(
      queryClient,
      api,
      sandboxKeys.list(scope),
      "list",
      recovery,
    ),
    // A recovery owner can only use an answer issued for this visit. Query
    // cache freshness must not defer that first read until the list poll.
    ...(recovery ? { refetchOnMount: "always" } : {}),
    refetchInterval: pollIntervalUnlessGatewayRefused(LIST_POLL_MS),
  });
}

export function useSandbox(id, { recovery = false } = {}) {
  const api = useSandboxesApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  return useQuery({
    ...sandboxReadOptions(
      queryClient,
      api,
      sandboxKeys.one(scope, id),
      "record",
      recovery,
    ),
    enabled: Boolean(id),
    refetchInterval: pollIntervalUnlessGatewayRefused(DETAIL_POLL_MS),
  });
}

export function useEnvironments(enabled) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.environments(scope),
    queryFn: () => api.environments(),
    enabled,
    retry,
  });
}

export function useSandboxSettings({ enabled = true, recovery = false } = {}) {
  const api = useSandboxesApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  return useQuery({
    ...sandboxReadOptions(
      queryClient,
      api,
      sandboxKeys.settings(scope),
      "settings",
      recovery,
    ),
    enabled,
  });
}

/**
 * What the settings read says about a size or template refusal, from the same
 * settings query Settings renders: whether it can send someone to Sandbox
 * settings' Sizes or Templates card (`canOffer`, `settingsCanOffer`), and the
 * stored offer's items that can't run here, as that card shows them (`kept`,
 * `refusedItems`), and how many items the stored list names (`stored`,
 * `storedCount`). Until that read has answered nothing is known: no card to
 * send to, and nothing to name. When it failed (a member's is refused),
 * nothing can be named, and whether the card has something to offer is read
 * from `caps` instead (`capsCanOffer`): a size or template this deployment
 * can run (offered, or held back only by the workspace) means the
 * workspace's admin can fix it, not whoever runs the deployment.
 * `refetch` reads it again.
 */
export function useSettingsOffer(refusal, caps) {
  const field = refusal?.field;
  const query = useSandboxSettings({
    enabled: field === "size" || field === "template",
  });
  return { ...settingsOfferFor(field, caps, query), refetch: query.refetch };
}

/** The offer from a specific Settings read, including the fallback for members. */
export function settingsOfferFor(field, caps, query) {
  const known = query.isSuccess;
  return {
    canOffer: known
      ? settingsCanOffer(query.data, field)
      : query.isError && capsCanOffer(caps, field),
    kept: known ? refusedItems(query.data, field) : [],
    stored: known ? storedCount(query.data, field) : null,
  };
}

/** `useSettingsOffer(refusal, caps).canOffer`. */
export function useSettingsCanOffer(refusal, caps) {
  return useSettingsOffer(refusal, caps).canOffer;
}

/**
 * Whether caps list a size or template (`field`) this deployment can run:
 * one that is available, or refused only by the workspace's own offer.
 */
export function capsCanOffer(caps, field) {
  const items =
    field === "size"
      ? caps?.sizes
      : field === "template"
        ? caps?.templates
        : null;
  return (items ?? []).some(
    (item) => item.available || item.refusedBy === "workspace",
  );
}

export function useSnapshots(id, enabled = true) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "snapshots"),
    queryFn: () => api.snapshots(id),
    enabled: Boolean(id) && enabled,
    // One that took long, or that somebody else took, appears by itself.
    refetchInterval: pollIntervalUnlessGatewayRefused(LIST_POLL_MS),
    retry,
  });
}

export function useActivity(id) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "activity"),
    queryFn: () => api.activity(id),
    // EE's account ids and system actor names stay out of the page.
    select: withActorWords,
    enabled: Boolean(id),
    refetchInterval: pollIntervalUnlessGatewayRefused(DETAIL_POLL_MS),
    retry,
  });
}

export function useSandboxMetrics(id, enabled = true) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "metrics"),
    queryFn: ({ signal }) => api.metrics(id, { signal }),
    enabled:
      Boolean(id) && Boolean(enabled) && typeof api.metrics === "function",
    refetchInterval: pollIntervalUnlessGatewayRefused(5_000, enabled),
    retry: false,
  });
}

/** The answer of a deployment whose sandboxes have no services. */
export const servicesNotOffered = (error) =>
  error?.code === "services_unavailable" || isRouteRefusedByGateway(error);

/** How long "this deployment has none" is taken for granted. */
const NO_SERVICES_HOLDS_MS = 5 * 60_000;

/**
 * The services of a sandbox, read again while the page is open. One read that
 * fails doesn't end that, unless the first one did (then "Try again" does) or
 * the deployment has none. That may be so for a moment only, so it is asked
 * again when somebody comes back to the page some minutes later.
 */
export function useSandboxServices(id, enabled = true) {
  const api = useSandboxesApi();
  const scope = useScope();
  const again = ({ state }) =>
    enabled &&
    !servicesNotOffered(state.error) &&
    (!state.error || state.data !== undefined);
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "services"),
    queryFn: ({ signal }) => api.services(id, { signal }),
    enabled:
      Boolean(id) && Boolean(enabled) && typeof api.services === "function",
    refetchInterval: (query) => (again(query) ? DETAIL_POLL_MS : false),
    refetchOnWindowFocus: ({ state }) =>
      !servicesNotOffered(state.error) ||
      (!isRouteRefusedByGateway(state.error) &&
        Date.now() - state.errorUpdatedAt > NO_SERVICES_HOLDS_MS),
    retry: false,
  });
}

/**
 * The policy the server keeps for a sandbox. A 404 is an answer (NO_POLICY),
 * not a failure: this server keeps none. It is read on opening and on coming back
 * to the page. `anew`: on opening also when another part of the page just did.
 */
export function useSandboxNetworkPolicy(
  id,
  enabled = true,
  { anew = false } = {},
) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "network-policy"),
    queryFn: ({ signal }) =>
      api.networkPolicy(id, { signal }).catch((error) => {
        if (error?.status === 404) return NO_POLICY;
        throw error;
      }),
    enabled:
      Boolean(id) &&
      Boolean(enabled) &&
      typeof api.networkPolicy === "function",
    ...(anew ? { refetchOnMount: "always" } : {}),
    retry: false,
  });
}

export const DEFAULT_FILE_WATCH_POLL_MS = 5_000;

/**
 * A 404 for a path reads the same whether that path or the whole sandbox isn't
 * there. Only when the sandbox itself still answers is it the path
 * (`error.pathGone`); otherwise what the sandbox says counts.
 */
async function readPath(api, id, read) {
  try {
    return await read();
  } catch (error) {
    if (error?.state !== OMEGA_STATE.NOT_FOUND && error?.status !== 404)
      throw error;
    const sandbox = await api.get(id);
    if (sandbox?.state !== "destroyed") error.pathGone = true;
    throw error;
  }
}

/** One file as text; `error.pathGone` when the sandbox is there without it. */
export const readFile = (api, id, path) =>
  readPath(api, id, () => api.readFile(id, path));

export function useFileList(id, path, enabled) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "files", path),
    queryFn: () =>
      path
        ? readPath(api, id, () => api.listFiles(id, path))
        : api.listFiles(id, path),
    enabled: Boolean(id) && enabled,
    retry,
  });
}

/**
 * Subscribe to live sandbox workspace file changes via `api.watchFiles` (SSE),
 * immediately invalidating the sandbox file list query on every change event.
 * Automatically falls back to periodic polling (`pollIntervalMs`, default 5s)
 * when live watch is unsupported or unavailable, and tears down cleanly with
 * zero leaked streams or timers on unmount or when `enabled` becomes false.
 */
const EXPIRED_RECONNECT_DELAYS_MS = [500, 1_500, 3_000];

function getClosedReason(ev) {
  const raw =
    typeof ev?.reason === "string"
      ? ev.reason
      : typeof ev?.data?.reason === "string"
        ? ev.data.reason
        : "";
  return raw.trim().toLowerCase();
}

export function useFileWatch(
  id,
  path = "",
  {
    enabled = true,
    recursive = true,
    pollIntervalMs = DEFAULT_FILE_WATCH_POLL_MS,
    onEvent,
  } = {},
) {
  const api = useSandboxesApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  const onEventRef = useRef(onEvent);
  onEventRef.current = onEvent;

  const [mode, setMode] = useState("idle");
  const [connected, setConnected] = useState(false);
  const [lastEvent, setLastEvent] = useState(null);

  useEffect(() => {
    if (!enabled || !id) {
      setMode("idle");
      setConnected(false);
      return undefined;
    }

    let active = true;
    let serverClosed = false;
    let fallbackTimer = null;
    let reconnectTimer = null;
    let reconnectAttempts = 0;
    let currentController = null;
    let currentHandle = null;

    const clearFallbackTimer = () => {
      if (fallbackTimer !== null) {
        clearInterval(fallbackTimer);
        fallbackTimer = null;
      }
    };

    const clearReconnectTimer = () => {
      if (reconnectTimer !== null) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
    };

    const closeCurrentStream = () => {
      const ctrl = currentController;
      const h = currentHandle;
      currentController = null;
      currentHandle = null;
      ctrl?.abort();
      h?.close?.();
    };

    const startFallbackPolling = () => {
      if (!active || serverClosed || fallbackTimer !== null) return;
      clearReconnectTimer();
      setMode("polling");
      setConnected(false);
      fallbackTimer = setInterval(() => {
        if (!active) return;
        void queryClient.invalidateQueries({
          queryKey: sandboxKeys.sub(scope, id, "files", path),
        });
      }, pollIntervalMs);
    };

    const scheduleExpiredReconnect = () => {
      if (!active || serverClosed || reconnectTimer !== null) return;
      if (reconnectAttempts >= EXPIRED_RECONNECT_DELAYS_MS.length) {
        startFallbackPolling();
        return;
      }
      const delayMs = EXPIRED_RECONNECT_DELAYS_MS[reconnectAttempts];
      reconnectAttempts += 1;
      setConnected(false);
      setMode("reconnecting");
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        if (!active || serverClosed) return;
        openStream({ isExpiredReconnect: true });
      }, delayMs);
    };

    const openStream = ({ isExpiredReconnect = false } = {}) => {
      if (!active || serverClosed) return;
      closeCurrentStream();
      const controller = new AbortController();
      currentController = controller;
      let attemptExpired = false;
      let opened = false;

      const handleAttemptFailure = () => {
        if (
          !active ||
          controller.signal.aborted ||
          attemptExpired ||
          serverClosed
        ) {
          return;
        }
        if (isExpiredReconnect && !opened) {
          scheduleExpiredReconnect();
        } else {
          startFallbackPolling();
        }
      };

      try {
        const handle = api.watchFiles(id, {
          path,
          recursive,
          signal: controller.signal,
          onOpen: () => {
            if (!active || controller.signal.aborted || serverClosed) return;
            opened = true;
            reconnectAttempts = 0;
            clearFallbackTimer();
            clearReconnectTimer();
            setMode("live");
            setConnected(true);
            if (isExpiredReconnect) {
              void queryClient.invalidateQueries({
                queryKey: sandboxKeys.sub(scope, id, "files"),
              });
            }
          },
          onEvent: (ev) => {
            if (!active || !ev || controller.signal.aborted || serverClosed) {
              return;
            }
            if (ev.event === "heartbeat") {
              opened = true;
              reconnectAttempts = 0;
              setMode("live");
              setConnected(true);
              return;
            }
            if (ev.event === "closed") {
              const reason = getClosedReason(ev);
              if (reason === "expired") {
                attemptExpired = true;
                closeCurrentStream();
                scheduleExpiredReconnect();
                return;
              }
              serverClosed = true;
              clearReconnectTimer();
              clearFallbackTimer();
              closeCurrentStream();
              setConnected(false);
              setMode("idle");
              void queryClient.invalidateQueries({
                queryKey: sandboxKeys.one(scope, id),
              });
              void queryClient.invalidateQueries({
                queryKey: sandboxKeys.sub(scope, id, "files"),
              });
              return;
            }
            if (
              ev.event === "change" ||
              ev.event === "create" ||
              ev.event === "modify" ||
              ev.event === "delete" ||
              ev.event === "rename"
            ) {
              const changeEvent = {
                type: ev.type || ev.event,
                path: typeof ev.path === "string" ? ev.path : "",
                ...(typeof ev.previousPath === "string"
                  ? { previousPath: ev.previousPath }
                  : {}),
                isDir: Boolean(ev.isDir),
                size: ev.size,
                mtimeMs: ev.mtimeMs,
                seq: ev.seq,
                at: ev.at,
              };
              opened = true;
              reconnectAttempts = 0;
              setMode("live");
              setConnected(true);
              setLastEvent(changeEvent);
              onEventRef.current?.(changeEvent);
              void queryClient.invalidateQueries({
                queryKey: sandboxKeys.sub(scope, id, "files"),
              });
            }
          },
        });

        if (
          currentController === controller &&
          !controller.signal.aborted &&
          !attemptExpired &&
          !serverClosed
        ) {
          currentHandle = handle;
        } else {
          handle?.close?.();
          return;
        }

        Promise.resolve(handle?.done).then(
          (result) => {
            if (
              !active ||
              controller.signal.aborted ||
              attemptExpired ||
              serverClosed
            ) {
              return;
            }
            if (result?.closed === true) return;
            if (result?.ok === false || result?.ended === true) {
              handleAttemptFailure();
            }
          },
          () => {
            handleAttemptFailure();
          },
        );
      } catch {
        handleAttemptFailure();
      }
    };

    if (typeof api.watchFiles !== "function") {
      startFallbackPolling();
    } else {
      openStream();
    }

    return () => {
      active = false;
      clearReconnectTimer();
      clearFallbackTimer();
      closeCurrentStream();
    };
  }, [api, enabled, id, path, pollIntervalMs, queryClient, recursive, scope]);

  return { mode, connected, lastEvent };
}

export function useFileContent(id, relPath) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "file", relPath),
    queryFn: () => readFile(api, id, relPath),
    enabled: Boolean(id) && Boolean(relPath),
    retry,
  });
}

/**
 * One file's bytes (for an inline image preview). Kept briefly: a preview is
 * re-read after any change in the sandbox, like the rest of its keys.
 */
export function useFileBlob(id, relPath, enabled) {
  const api = useSandboxesApi();
  const scope = useScope();
  return useQuery({
    queryKey: sandboxKeys.sub(scope, id, "blob", relPath),
    queryFn: ({ signal }) => api.downloadFile(id, relPath, { signal }),
    enabled: Boolean(id) && Boolean(relPath) && enabled,
    staleTime: 30_000,
    gcTime: 60_000,
    retry,
  });
}

/**
 * Something that is pressed starts now or not at all. The library would keep
 * it while there is no connection, with the button turning, and start it by
 * itself when the connection is back, even hours later on another page.
 */
const NOW = { networkMode: "always" };

/**
 * One mutation per sandbox verb. Each success refreshes everything under the
 * workspace's sandbox keys (list, detail, files, snapshots, activity).
 */
export function useSandboxMutation(run, options = {}) {
  const api = useSandboxesApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (variables) => run(api, variables),
    // A retried (idempotent) mutation is re-sent soon; the user is waiting on it.
    retryDelay: 400,
    ...NOW,
    ...options,
    onSuccess: async (data, variables, context) => {
      await queryClient.invalidateQueries({ queryKey: sandboxKeys.all(scope) });
      await options.onSuccess?.(data, variables, context);
    },
  });
}

/**
 * Save of one text file. `run` answers { file, saved }: the file as it is in
 * the sandbox now (null when there is none), and whether this save wrote it.
 * The page has that file at once: every other read is refreshed too, but on a
 * busy machine that takes seconds, and the person who pressed Save isn't kept
 * waiting for it.
 */
export function useSaveFile(sandboxId, path, run, { onSaved } = {}) {
  const api = useSandboxesApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  return useMutation({
    ...NOW,
    mutationFn: (variables) => run(api, variables),
    onSuccess: ({ file, saved }, variables) => {
      if (file)
        queryClient.setQueryData(
          sandboxKeys.sub(scope, sandboxId, "file", path),
          file,
        );
      if (saved) onSaved?.(file, variables);
      void queryClient.invalidateQueries({ queryKey: sandboxKeys.all(scope) });
    },
  });
}

const startsWith = (key, prefix) =>
  prefix.every((part, index) => key[index] === part);

/** The reads keyed by one path in a sandbox: a file, its bytes, a folder's list. */
const PATH_PARTS = new Set(["file", "blob", "files"]);

/** True for a read of `path`, or of anything under it, in the sandbox `own` keys. */
function readsPath(key, own, path) {
  if (!startsWith(key, own) || !PATH_PARTS.has(key[own.length])) return false;
  const read = key[own.length + 1];
  return (
    typeof read === "string" && (read === path || read.startsWith(`${path}/`))
  );
}

/**
 * Rename, move or delete of one path from the Files list. `onSuccess` runs
 * FIRST, so the open file follows the change (shown at its new path, or
 * closed) before anything is read again. Then every Sandboxes read is
 * refreshed except the reads of the old path and of anything under it, which
 * are dropped: the path is gone, so reading it again would only get a 404.
 * The open file's own query is still mounted at that moment (React applies
 * the change on its next render), so leaving it out is what keeps it unread.
 */
export function usePathMutation(sandboxId, path, run, options = {}) {
  const api = useSandboxesApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (variables) => run(api, variables),
    retryDelay: 400,
    ...NOW,
    ...options,
    onSuccess: async (data, variables, context) => {
      await options.onSuccess?.(data, variables, context);
      const own = sandboxKeys.one(scope, sandboxId);
      const gone = (query) => readsPath(query.queryKey, own, path);
      queryClient.removeQueries({ predicate: gone });
      await queryClient.invalidateQueries({
        queryKey: sandboxKeys.all(scope),
        predicate: (query) => !gone(query),
      });
    },
  });
}

/**
 * Delete, from the sandbox's own page. `onDeleted` runs FIRST (the page leaves
 * for the list), then every Sandboxes read is refreshed except the deleted
 * sandbox's own record and its parts, which are only marked stale. Re-reading
 * that record while its page was still mounted turned the page into a deleted
 * sandbox's page, whose redirect to Activity raced the list navigation and
 * sometimes won (both times it was tried with a 1280 px wide window). A
 * later visit reads the record fresh.
 */
export function useDeleteSandbox(id, { onDeleted, onError } = {}) {
  const api = useSandboxesApi();
  const scope = useScope();
  const queryClient = useQueryClient();
  return useMutation({
    ...NOW,
    // `request`: { signal, onSend }, to take it back before it has gone out.
    mutationFn: (request) => api.destroy(id, request),
    retryDelay: 400,
    onError,
    onSuccess: async (data) => {
      onDeleted?.(data);
      const own = sandboxKeys.one(scope, id);
      await queryClient.cancelQueries({ queryKey: own });
      await queryClient.invalidateQueries({
        queryKey: own,
        refetchType: "none",
      });
      await queryClient.invalidateQueries({
        queryKey: sandboxKeys.all(scope),
        predicate: (query) => !startsWith(query.queryKey, own),
      });
    },
  });
}

// Recovery projects only a settled answer, never a cached observer snapshot.
const object = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const idOf = (value) =>
  typeof value === "string" && /^[\w.-]{1,120}$/.test(value) ? value : null;
const text = (value) => typeof value === "string" && value.trim().length > 0;
const labelOf = (value, fallback) =>
  text(value) && /^[^\p{Cc}\p{Cf}\p{Zl}\p{Zp}]{1,120}$/u.test(value)
    ? value.trim()
    : fallback;
const knownCount = (value) =>
  Number.isSafeInteger(value) && value >= 0 ? value : null;
const idList = (value) =>
  Array.isArray(value) &&
  value.every(idOf) &&
  new Set(value).size === value.length;
const refusalFields = new Set(["deployment", "size", "template"]);
const itemRefusals = new Set([
  "host",
  "ceiling",
  "operator",
  "workspace",
  "size",
]);
const noCandidates = () => ({
  ordinaryFormUsable: false,
  pairs: [],
  repairs: [],
});
const noCap = () => ({ visibleActiveCount: null, maxActiveSandboxes: null });

function markerFor(value) {
  if (
    value == null ||
    (object(value) && Object.keys(value).length === 0) ||
    value === "" ||
    (Array.isArray(value) && !value.length)
  )
    return null;
  const code =
    value.code === SANDBOXES_UNAVAILABLE
      ? SANDBOXES_UNAVAILABLE
      : text(value.code)
        ? "other"
        : null;
  const field = refusalFields.has(value.field)
    ? value.field
    : value.field == null && code === SANDBOXES_UNAVAILABLE
      ? "deployment"
      : "unknown";
  return {
    field,
    code,
    full: code === SANDBOXES_UNAVAILABLE && field !== "unknown",
    templateBlock: null,
    findings: [],
  };
}

// Recognize finite item-level clauses; only numbers and a known unit leave this parser.
const quantity = String.raw`(\d+(?:\.\d+)?)(?: (v?cpus?|cores?|[kmgt]i?b)(?: of (?:memory|ram))?)?`;
const hostFirst = new RegExp(
  `^The container host (?:only )?has ${quantity}(?:; this size needs ${quantity})?(?=[.!?](?:\\s|$)|[;:]|$)`,
  "i",
);
const sizeFirst = new RegExp(
  `^This size needs ${quantity}, but (?:(?:the container host (?:only )?has ${quantity})|(?:(?:only )?${quantity} (?:is|are) available on the container host))(?=[.!?](?:\\s|$)|[;:]|$)`,
  "i",
);
const ceiling = new RegExp(
  `^Above this deployment's sandbox limit \\(${quantity}(?:, ${quantity})?\\)(?=[.!?](?:\\s|$)|[;:]|$)`,
  "i",
);
const missingImage =
  /^This template's image (?:is not on the container host(?: yet)?|is missing on this deployment|isn't installed)(?:\.(?:\s|$)|$)/i;
const imageLimit =
  /^(?:Its image is larger than this deployment allows|(?:This template's|The) image exceeds this deployment's image size limit)(?:\.(?:\s|$)|$)/i;
const policy =
  /^(?:Not offered on this deployment|An operator has not offered this template)(?:\.(?:\s|$)|$)/i;
const sizeFitReason =
  /^Needs at least (?:Small|Medium|Large|XL)(?:[.,;](?:\s|$)|$)/i;

function measure(raw, unit) {
  const value = Number(raw);
  if (!unit || !Number.isFinite(value)) return [];
  const normalized = /cpu|core/i.test(unit)
    ? "CPU"
    : unit.toUpperCase().replace("I", "i");
  return [{ value, unit: normalized }];
}

function itemFinding(row, field, itemId) {
  const reason = typeof row.reason === "string" ? row.reason.trim() : "";
  const finding = (kind, required = [], observed = []) => [
    { kind, itemId, required, observed },
  ];
  if (row.available !== false || row.refusedBy === "workspace") return [];
  if (row.refusedBy === "operator" || (!row.refusedBy && policy.test(reason)))
    return finding("restricted");
  if (field === "template") {
    if (
      row.refusedBy === "size" ||
      (!row.refusedBy && sizeFitReason.test(reason))
    )
      return finding("size-fit");
    if (row.refusedBy && row.refusedBy !== "host") return [];
    if (missingImage.test(reason)) return finding("image-missing");
    if (imageLimit.test(reason)) return finding("image-limit");
    return [];
  }
  const limit = ceiling.exec(reason);
  if (row.refusedBy === "ceiling" || (!row.refusedBy && limit)) {
    return finding(
      "ceiling",
      [],
      limit
        ? [...measure(limit[1], limit[2]), ...measure(limit[3], limit[4])]
        : [],
    );
  }
  const host = hostFirst.exec(reason);
  const size = sizeFirst.exec(reason);
  if (row.refusedBy === "host" || (!row.refusedBy && (host || size))) {
    if (host)
      return finding(
        "host",
        measure(host[3], host[4] ?? host[2]),
        measure(host[1], host[2]),
      );
    if (size)
      return finding(
        "host",
        measure(size[1], size[2]),
        measure(size[3] ?? size[5], size[4] ?? size[6]),
      );
    return finding("host");
  }
  return [];
}

function validCatalog(rows) {
  return (
    Array.isArray(rows) &&
    rows.every((row) => object(row) && idOf(row.id)) &&
    idList(rows.map(({ id }) => id))
  );
}

function itemFacts(rows, field) {
  if (!validCatalog(rows)) return [];
  return rows.map((row) => ({
    id: row.id,
    label: labelOf(field === "size" ? row.label : row.name, row.id),
    available: typeof row.available === "boolean" ? row.available : null,
    refusedBy: itemRefusals.has(row.refusedBy) ? row.refusedBy : null,
    minimumSizeId: field === "template" ? idOf(row.minSize) : null,
    findings: itemFinding(row, field, row.id),
  }));
}

function currentItem(row) {
  return row.available === true && row.refusedBy == null;
}

function withRefusalCoverage(caps, offer = null) {
  const marker = caps.createRefusal;
  if (marker?.field !== "size" && marker?.field !== "template") return caps;
  const isSize = marker.field === "size";
  // Keep the public findings and the full-block proof independent of Settings.
  const affected = (isSize ? caps.sizes : caps.templates).filter(
    (item) => item.refusedBy !== "workspace",
  );
  const knownSizes =
    caps.sizes.length > 0 &&
    caps.sizes.every(
      (item) =>
        typeof item.available === "boolean" &&
        (!item.available || item.refusedBy === null),
    );
  const sizeFit = (item) =>
    !isSize &&
    item.available === true &&
    !item.refusedBy &&
    knownSizes &&
    sizeRank(item.minimumSizeId) >= 0 &&
    caps.sizes.every(
      (size) =>
        !currentItem(size) ||
        (sizeRank(size.id) >= 0 &&
          sizeRank(size.id) < sizeRank(item.minimumSizeId)),
    );
  const findings = (item) =>
    sizeFit(item)
      ? [{ kind: "size-fit", itemId: item.id, required: [], observed: [] }]
      : item.findings;
  const completelyBlocked = (rows) =>
    rows.length > 0 &&
    rows.every((item) => item.available === false || sizeFit(item));
  const complete = completelyBlocked(affected);
  // Checked membership can narrow the subtype only; full and findings stay public.
  const checked = !isSize && offer?.offeredIds.template;
  const covered = checked?.length
    ? affected.filter(({ id }) => checked.includes(id))
    : affected;
  const first =
    (!checked?.length || checked.length === covered.length) &&
    completelyBlocked(covered) &&
    findings(covered[0])[0]?.kind;
  const templateBlock =
    !isSize &&
    first &&
    covered.every((item) => findings(item)[0]?.kind === first)
      ? first
      : null;
  return {
    ...caps,
    createRefusal: {
      ...marker,
      full: marker.full || complete,
      templateBlock,
      findings: affected.flatMap(findings),
    },
  };
}

export function recoveryCapsFor(caps) {
  if (!object(caps)) return null;
  const createRefusal = markerFor(caps.createRefusal);
  if (
    !createRefusal &&
    !choiceCatalog(caps.sizes) &&
    !choiceCatalog(caps.templates) &&
    !createFormCaps(caps)
  )
    return null;
  return withRefusalCoverage({
    createRefusal,
    sizes: itemFacts(caps.sizes, "size"),
    templates: itemFacts(caps.templates, "template"),
    defaultSizeId: idOf(caps.defaultSize),
    defaultTemplateId: idOf(caps.defaultTemplate),
  });
}

const fieldKeys = { size: "sizes", template: "templates" };
const optionalIdList = (value) => value === undefined || idList(value);

// Older template-choice code accepts legacy string reasons. Do not present
// untyped rows or non-string reasons to a membership or save calculation.
const choiceCatalog = (rows) =>
  validCatalog(rows) &&
  rows.every(
    (row) =>
      typeof row.available === "boolean" &&
      (row.reason == null || typeof row.reason === "string") &&
      (row.refusedBy == null || itemRefusals.has(row.refusedBy)) &&
      (!row.available || row.refusedBy == null),
  );

export function recoveryOfferFor(view, { requiresEdit = true } = {}) {
  if (
    !object(view?.operator) ||
    !object(view.settings) ||
    (requiresEdit && (view.canEdit ?? view.caps?.settings?.canEdit) === false)
  )
    return null;
  const fields = (project) =>
    Object.fromEntries(
      Object.entries(fieldKeys).map(([field, key]) => [
        field,
        project(field, key),
      ]),
    );
  const membership = fields((field, key) =>
    idList(view.operator[key]) &&
    choiceCatalog(view.caps?.[key]) &&
    optionalIdList(view.settings[key])
      ? offeredIds(view, field)
      : null,
  );
  return {
    offeredIds: membership,
    storedCount: fields((field, key) =>
      optionalIdList(view.settings[key]) ? storedCount(view, field) : null,
    ),
    requiresEdit,
  };
}

const finitePositive = (value) => Number.isFinite(value) && value > 0;
const limitShape = (value) =>
  object(value) &&
  [value.cpus, value.memoryMb, value.pidsLimit].every(finitePositive);
const strings = (value) => Array.isArray(value) && value.every(text);

function createFormCaps(caps) {
  const ttl = caps.idleTtlSeconds;
  const limits = caps.limits;
  return (
    strings(caps.images) &&
    strings(caps.networkModes) &&
    caps.networkModes.includes("none") &&
    finitePositive(ttl?.min) &&
    finitePositive(ttl?.default) &&
    finitePositive(ttl?.max) &&
    ttl.min <= ttl.default &&
    ttl.default <= ttl.max &&
    limitShape(limits?.default) &&
    limitShape(limits?.min) &&
    limitShape(limits?.max) &&
    (caps.sizes === undefined || validCatalog(caps.sizes)) &&
    (caps.templates === undefined || validCatalog(caps.templates))
  );
}

function fitFor(size, template) {
  if (sizeRank(size.id) < 0 || sizeRank(template.minSize) < 0) return "unknown";
  return sizeRank(size.id) >= sizeRank(template.minSize)
    ? "verified"
    : "incompatible";
}

function formAllows(caps, size, template, image) {
  if (
    !createFormCaps(caps) ||
    (size ? !limitShape(size) : !canUseCustomLimits(caps))
  )
    return false;
  const form = {
    ...initialForm(caps),
    ...chooseSize(caps, size?.id ?? CUSTOM_SIZE),
    source: template ? "catalog" : "image",
    template: template?.id ?? "",
    image: image ?? "",
    network: "none",
  };
  if (!size) {
    // The default limits need not fit the template. To prove a custom path,
    // validate the largest permitted input for each field against the real form.
    for (const { key, integer } of LIMIT_FIELDS) {
      const max = caps.limits.max[key];
      form[key] = String(integer ? Math.floor(max) : max);
    }
  }
  return Object.keys(validateForm(form, caps)).length === 0;
}

function makePair(caps, size, template) {
  const fit = fitFor(size, template);
  return {
    sizeId: size.id,
    templateId: template.id,
    fit,
    formValid: fit === "verified" && formAllows(caps, size, template),
  };
}

const verifiedPair = ({ fit, formValid }) => fit === "verified" && formValid;
const defaultFirst = (rows, id) => [
  ...rows.filter((row) => row.id === id),
  ...rows.filter((row) => row.id !== id),
];
const explicitlyExcluded = (row) =>
  row.available === false && row.refusedBy === "workspace";

function afterOffer(caps, size, template) {
  const enable = (rows, target) =>
    rows.map((row) =>
      row === target ? { ...row, available: true, refusedBy: null } : row,
    );
  return {
    ...caps,
    sizes: enable(caps.sizes, size),
    templates: enable(caps.templates, template),
  };
}

function fullSettingsView(view) {
  const { operator, settings } = view;
  return (
    Object.values(fieldKeys).every(
      (key) => idList(operator[key]) && optionalIdList(settings[key]),
    ) &&
    strings(operator.images) &&
    (settings.images == null || strings(settings.images)) &&
    knownCount(operator.maxActivePerWorkspace) > 0 &&
    finitePositive(settings.idleTtlSeconds ?? operator.idleTtlSeconds)
  );
}

function sameOffer(left, right) {
  return (
    left?.length === right?.length && left?.every((id) => right.includes(id))
  );
}

function savedRepairs(caps, offer, view, sizes, templates) {
  if (
    !offer?.offeredIds.size ||
    !offer.offeredIds.template ||
    !object(view?.operator) ||
    !object(view.settings) ||
    !choiceCatalog(caps.sizes) ||
    !choiceCatalog(caps.templates) ||
    !fullSettingsView(view)
  )
    return [];
  // Reuse the real Settings form, with the primary leg's catalog. A stale or
  // contradictory offer cannot supply a save plan for a different catalog.
  const joined = { ...view, caps };
  if (
    !Object.keys(fieldKeys).every((field) =>
      sameOffer(offer.offeredIds[field], offeredIds(joined, field)),
    )
  )
    return [];
  // Both the current primary catalog and the authorized Settings card must
  // allow the proposal. Checked IDs alone do not reconcile conflicting fit.
  if (!choiceCatalog(view.caps?.sizes) || !choiceCatalog(view.caps?.templates))
    return [];
  const sizeEditable = (item) => currentItem(item) || explicitlyExcluded(item);
  const templateEditable = (item) =>
    sizeEditable(item) ||
    (item.available === false && item.refusedBy === "size");
  const shownSizes = new Set(
    view.caps.sizes.filter(sizeEditable).map(({ id }) => id),
  );
  const shownTemplates = new Map(
    view.caps.templates.filter(templateEditable).map((item) => [item.id, item]),
  );
  const before = settingsFormFrom(joined);
  const beforePayload = JSON.stringify(buildSettingsPayload(before, joined));
  const sizeChoicesById = new Set(
    sizeChoices(joined)
      .filter((row) => row.selectable)
      .map(({ id }) => id),
  );
  const templateChoicesById = new Set(
    templateChoices(joined)
      .filter((row) => row.selectable)
      .map(({ id }) => id),
  );
  const storedDefault = view.settings.defaultSize ?? caps.defaultSize;
  const badDefault = sizes.some(
    (size) => size.id === storedDefault && size.available === false,
  );
  const retained = (field, row) => offer.offeredIds[field].includes(row.id);
  const blocked = (field, rows) =>
    offer.offeredIds[field].filter((id) =>
      rows.some(
        (row) =>
          row.id === id && row.available === false && !explicitlyExcluded(row),
      ),
    );
  const proposals = [];
  for (const size of sizes) {
    if (
      !sizeChoicesById.has(size.id) ||
      !shownSizes.has(size.id) ||
      !sizeEditable(size)
    )
      continue;
    for (const template of templates) {
      if (
        !templateChoicesById.has(template.id) ||
        !templateEditable(template) ||
        shownTemplates.get(template.id)?.minSize !== template.minSize
      )
        continue;
      const keepSize = retained("size", size);
      const keepTemplate = retained("template", template);
      if (
        (keepSize && explicitlyExcluded(size)) ||
        (keepTemplate && explicitlyExcluded(template))
      )
        continue;
      // A template refused for fit needs an actual newly offered size, not
      // just the selection of another already checked size in the draft.
      if (
        (template.refusedBy === "size" ||
          shownTemplates.get(template.id)?.refusedBy === "size") &&
        keepSize
      )
        continue;
      const pair = makePair(afterOffer(caps, size, template), size, template);
      if (!verifiedPair(pair)) continue;
      const excludedIds = {
        size: keepSize ? [] : [size.id],
        template: keepTemplate ? [] : [template.id],
      };
      const add = (kind, removeIds = [], defaultChange = false) => {
        const next = reconcileDefaults(
          {
            ...before,
            sizes: [
              ...before.sizes.filter(
                (id) => kind !== "cleanup-size" || !removeIds.includes(id),
              ),
              ...excludedIds.size,
            ],
            templates: [
              ...before.templates.filter(
                (id) => kind !== "cleanup-template" || !removeIds.includes(id),
              ),
              ...excludedIds.template,
            ],
            ...(defaultChange ? { defaultSize: size.id } : {}),
          },
          joined,
        );
        const payload = buildSettingsPayload(next, joined);
        const sentSizes = payload.sizes ?? joined.operator.sizes;
        const sentTemplates = payload.templates ?? joined.operator.templates;
        const netChange =
          sentSizes.includes(size.id) &&
          sentTemplates.includes(template.id) &&
          !removeIds.some((id) =>
            (kind === "cleanup-size" ? sentSizes : sentTemplates).includes(id),
          ) &&
          (!defaultChange ||
            (payload.defaultSize ?? joined.operator.defaultSize) === size.id) &&
          JSON.stringify(payload) !== beforePayload;
        const save =
          Object.keys(validateSettings(next, joined)).length === 0
            ? "verified"
            : "rejected";
        proposals.push({
          kind,
          pair,
          excludedIds,
          removeIds,
          netChange,
          save,
          badDefault: defaultChange,
          requiresEditEvidence: offer.requiresEdit,
        });
      };
      if (!keepSize && !keepTemplate) add("offer-both");
      else if (!keepSize) {
        add("offer-size");
        if (badDefault) add("size-default", [], true);
      } else if (!keepTemplate) add("offer-template");
      else if (currentItem(size) && currentItem(template)) {
        const blockedSizes = blocked("size", sizes);
        const blockedTemplates = blocked("template", templates);
        if (blockedSizes.length) add("cleanup-size", blockedSizes);
        if (blockedTemplates.length) add("cleanup-template", blockedTemplates);
      }
    }
  }
  return proposals;
}

function independentRepairs(caps, marker, sizes, templates) {
  // A denied offer does not reconstruct a settings draft. Only a catalog row
  // explicitly excluded by this workspace can prove a new offer, and only
  // alongside an independently available, compatible other dimension.
  if (!marker?.full || !(knownCount(caps.maxActiveSandboxes) > 0)) return [];
  const repairs = [];
  for (const size of sizes) {
    for (const template of templates) {
      const excludedSize =
        marker.field === "size" &&
        explicitlyExcluded(size) &&
        currentItem(template);
      const excludedTemplate =
        marker.field === "template" &&
        explicitlyExcluded(template) &&
        currentItem(size);
      if (!excludedSize && !excludedTemplate) continue;
      const pair = makePair(afterOffer(caps, size, template), size, template);
      if (!verifiedPair(pair)) continue;
      repairs.push({
        kind: excludedSize ? "offer-size" : "offer-template",
        pair,
        excludedIds: {
          size: excludedSize ? [size.id] : [],
          template: excludedTemplate ? [template.id] : [],
        },
        removeIds: [],
        netChange: true,
        save: "verified",
        badDefault: false,
        requiresEditEvidence: false,
      });
    }
  }
  return repairs;
}

export function recoveryCandidatesFor({ caps, offer, settingsView }) {
  if (!object(caps)) return noCandidates();
  const sizes = defaultFirst(
    validCatalog(caps.sizes) ? caps.sizes : [],
    caps.defaultSize,
  );
  const templates = defaultFirst(
    validCatalog(caps.templates) ? caps.templates : [],
    caps.defaultTemplate,
  );
  const currentSizes = sizes.filter(currentItem);
  const currentTemplates = templates.filter(currentItem);
  const formPairs = currentSizes.flatMap((size) =>
    currentTemplates.map((template) => makePair(caps, size, template)),
  );
  const marker = markerFor(caps.createRefusal);
  const pairs = marker
    ? []
    : formPairs.filter(
        (pair) =>
          (!offer?.offeredIds.size ||
            offer.offeredIds.size.includes(pair.sizeId)) &&
          (!offer?.offeredIds.template ||
            offer.offeredIds.template.includes(pair.templateId)),
      );
  // The existing normal form can also accept a legacy template with no
  // explicit minimum. That fallback is not proof of fit for mixed recovery.
  const legacyMinimum = currentTemplates.some(
    (template) =>
      template.minSize == null &&
      currentSizes.some(
        (size) => sizeRank(size.id) >= 0 && formAllows(caps, size, template),
      ),
  );
  const ordinaryFormUsable =
    !marker &&
    (formPairs.some(verifiedPair) ||
      legacyMinimum ||
      currentTemplates.some((template) => formAllows(caps, null, template)) ||
      (createFormCaps(caps) &&
        extraImages(caps).some((image) =>
          [...currentSizes, null].some((size) =>
            formAllows(caps, size, null, image),
          ),
        )));
  if (marker && marker.field !== "size" && marker.field !== "template")
    return { ordinaryFormUsable, pairs, repairs: [] };
  const saved = savedRepairs(caps, offer, settingsView, sizes, templates);
  let independent = formPairs.some(verifiedPair)
    ? []
    : independentRepairs(caps, marker, sizes, templates);
  if (settingsView && offer?.offeredIds.size && offer.offeredIds.template) {
    // A caps-only hypothesis must not override an actual Settings constraint.
    // Preserve the independently safe version only where that edit validates.
    independent = independent.filter(({ kind, pair }) =>
      saved.some(
        (repair) =>
          repair.kind === kind &&
          repair.save === "verified" &&
          repair.netChange &&
          repair.pair.sizeId === pair.sizeId &&
          repair.pair.templateId === pair.templateId,
      ),
    );
  }
  const repairs = [...saved, ...independent].sort(
    (a, b) => Number(a.kind === "offer-both") - Number(b.kind === "offer-both"),
  );
  return { ordinaryFormUsable, pairs, repairs };
}

const recordStates = new Set([
  "active",
  "paused",
  "hibernated",
  "frozen",
  "destroyed",
  "recovery_required",
]);
const listRow = (row) =>
  object(row) && text(row.id) && recordStates.has(row.state);
const knownListRows = (rows) =>
  Array.isArray(rows) && Array.from(rows).every(listRow);

// Stands for a number that the server sends without saying who sets it: it may
// not hold (lib/runningLimit.js), so no count reaches it and nothing is off.
const NOT_REACHED = Number.MAX_SAFE_INTEGER;

export function recoveryCapFor(listData) {
  const rows = listData?.sandboxes;
  const sent = knownCount(listData?.caps?.maxActiveSandboxes);
  // A valid list can still lack a usable count. Running rows may omit pausedAt;
  // other malformed fields must not silently include or exclude a row.
  const countable =
    knownListRows(rows) &&
    rows.every(
      (row) =>
        typeof row.origin === "string" &&
        (!("pausedAt" in row) ||
          row.pausedAt === null ||
          typeof row.pausedAt === "string"),
    );
  return {
    visibleActiveCount: countable
      ? rows.filter(
          (row) =>
            row.state === "active" &&
            row.origin !== "agent_run" &&
            !row.pausedAt,
        ).length
      : null,
    maxActiveSandboxes:
      sent === null || runningLimitOf(listData.caps) ? sent : NOT_REACHED,
  };
}

const recordOpened = () => ({
  operation: "record",
  origin: "http",
  status: 200,
  marker: null,
  reason: { kind: "absent", family: null },
  message: { kind: "absent", family: null },
  reasonAuthority: null,
  reasonFamily: null,
  diagnostic: null,
  record: "opened",
  settingsDenial: null,
  create: null,
  failure: null,
});

const emptyProjection = () => ({
  caps: null,
  offer: null,
  candidates: noCandidates(),
  cap: noCap(),
});
const cancellation = (error) =>
  isCancelledError(error) || error?.name === "AbortError";
const otherFailure = () => ({ kind: "other", retryAfter: null });

export function recoveryLegFor(leg, settlement) {
  const { kind, data, error, settledAt } = settlement;
  if (kind === "cancelled" || (kind === "error" && cancellation(error)))
    return { kind: "cancelled", settledAt };
  const failed = (failure = otherFailure()) => ({
    kind: "failed",
    settledAt,
    failure,
  });
  const confirmed = (wire, projection = emptyProjection()) => ({
    kind: "confirmed",
    settledAt,
    wire,
    ...projection,
  });
  if (kind === "error") {
    const wire = error?.sandboxesFacts;
    if (wire?.operation !== leg) return failed();
    const failure = wire.failure ?? otherFailure();
    if (wire.origin === "http") {
      if (
        leg === "settings" &&
        wire.status === 403 &&
        wire.settingsDenial === "possible-role-denial"
      ) {
        return { kind: "possible-role-denial", settledAt, wire, failure };
      }
      if (
        (wire.marker === "deployment-off" &&
          (wire.status === 409 || wire.status === 503)) ||
        (leg === "record" &&
          (wire.record === "not-found" || wire.record === "private"))
      )
        return confirmed(wire);
    }
    return failed(failure);
  }
  if (kind !== "success") return failed();
  if (leg === "record")
    return listRow(data) ? confirmed(recordOpened()) : failed();
  const wire = data?.facts;
  const rawCaps = recoveryCapsFor(data?.caps);
  if (
    wire?.operation !== leg ||
    wire.origin !== "http" ||
    wire.status !== 200 ||
    !rawCaps
  )
    return failed();
  if (
    leg === "list" &&
    !knownListRows(data.sandboxes) &&
    !(wire.marker === "deployment-off" && data.sandboxes === undefined)
  )
    return failed();
  if (
    leg === "settings" &&
    wire.marker !== "deployment-off" &&
    (!object(data.operator) ||
      !object(data.settings) ||
      (data.canEdit ?? data.caps?.settings?.canEdit) === false ||
      !fullSettingsView(data))
  )
    return failed();
  const offer =
    leg === "settings" && wire.marker !== "deployment-off"
      ? recoveryOfferFor(data)
      : null;
  return confirmed(wire, {
    caps: offer ? withRefusalCoverage(rawCaps, offer) : rawCaps,
    offer,
    candidates: recoveryCandidatesFor({
      caps: data.caps,
      offer,
      settingsView: offer ? data : null,
    }),
    cap: leg === "list" ? recoveryCapFor(data) : noCap(),
  });
}

const registries = new WeakMap();
const recoveryQueryFns = new WeakSet();
const legacySettlements = new WeakMap();

// The unmigrated refusal banner needs the actual data or error from each
// adopted leg, not the current cache or another copy of the recovery model.
export async function readLegacyRecoveryTicket(ticket) {
  await ticket.outcome;
  const result = legacySettlements.get(ticket);
  if (result?.kind === "success") return { isSuccess: true, data: result.data };
  if (result?.kind === "error") return { isError: true, error: result.error };
  return { isError: true, cancelled: true };
}
const keyId = (key) => JSON.stringify(key);
const scopeKey = (scope, leg) => {
  if (leg === "list") return sandboxKeys.list(scope.workspaceId);
  if (leg === "settings") return sandboxKeys.settings(scope.workspaceId);
  return sandboxKeys.one(scope.workspaceId, scope.recordId);
};

function legOf(key) {
  if (key[0] !== "omega-sandboxes") return null;
  if (key.length === 3 && (key[2] === "list" || key[2] === "settings"))
    return key[2];
  return key.length === 4 && key[2] === "sandbox" && text(key[3])
    ? "record"
    : null;
}

const wallClock = () => Date.now();
const monotonicClock = () => globalThis.performance?.now() ?? Date.now();

function deferred() {
  let resolve;
  const promise = new Promise((finish) => {
    resolve = finish;
  });
  return { promise, resolve };
}

function createRegistry(queryClient) {
  const cache = queryClient.getQueryCache();
  const slots = new Map();
  const listeners = new Set();
  const provenance = new WeakMap();
  let nextId = 0;
  let generation = 0;
  let sequence = 0;
  let lastIssue = 0;
  const stamp = (clock) => {
    lastIssue = Math.max(lastIssue, clock());
    return { issuedAt: lastIssue, sequence: ++sequence };
  };
  const slotFor = (key) => {
    const id = keyId(key);
    if (!slots.has(id))
      slots.set(id, { id, current: null, draining: new Set() });
    return slots.get(id);
  };
  const release = (slot) => {
    if (!slot.current && !slot.draining.size) slots.delete(slot.id);
  };
  const selected = (key) =>
    Array.from(listeners).reduce(
      (latest, candidate) =>
        candidate.keys.has(keyId(key)) &&
        (!latest || latest.generation < candidate.generation)
          ? candidate
          : latest,
      null,
    );

  function finish(slot, flight, settlement) {
    if (flight.finished) return;
    flight.finished = true;
    if (slot.current === flight) slot.current = null;
    flight.unwatchSignal?.();
    if (flight.attempts) slot.draining.add(flight);
    else flight.transport.resolve();
    const { ticket } = flight;
    const event =
      ticket.leg === "record" &&
      settlement.kind === "success" &&
      settlement.data?.id !== ticket.key[3]
        ? { ...settlement, data: null }
        : settlement;
    let outcome;
    try {
      outcome = recoveryLegFor(ticket.leg, event);
    } catch {
      // Normalization must not change the legacy Query result on bad data.
      outcome = {
        kind: "failed",
        settledAt: event.settledAt,
        failure: otherFailure(),
      };
    }
    if (outcome.kind === "confirmed" && outcome.caps) {
      provenance.set(outcome, {
        caps: event.data.caps,
        view: ticket.leg === "settings" && outcome.offer ? event.data : null,
        workspaceId: ticket.key[1],
        generation: ticket.generation,
      });
    }
    if (ticket.leg === "list" || ticket.leg === "settings")
      legacySettlements.set(ticket, settlement);
    flight.result.resolve(outcome);
    release(slot);
  }

  function cancelFlight(slot, flight) {
    finish(slot, flight, { kind: "cancelled", settledAt: flight.now() });
  }

  // A TanStack retryer can disappear silently on a replacing refetch. The
  // native promise is also needed when no query function has run (offline pause).
  function watchPromise(slot, flight, query) {
    if (!query || flight.query === query) return;
    flight.query = query;
    flight.ticket.fetchStatus =
      query.state.fetchStatus === "paused" ? "paused" : "fetching";
    queueMicrotask(() => {
      if (flight.finished) return;
      const promise = query.promise;
      promise?.catch((error) => {
        if (!isCancelledError(error) || flight.finished) return;
        cancelFlight(slot, flight);
        if (query.promise !== promise && query.state.fetchStatus !== "idle")
          observeStart(query);
      });
    });
  }

  function begin(slot, key, leg, query, manual) {
    const listener = manual ? null : selected(key);
    const now = manual?.now ?? listener?.now ?? wallClock;
    const result = deferred();
    const transport = deferred();
    const flight = {
      result,
      transport,
      now,
      owned: Boolean(manual),
      finished: false,
      attempts: 0,
      ran: false,
    };
    flight.ticket = {
      id: ++nextId,
      key,
      leg,
      generation: manual?.generation ?? listener?.generation ?? 0,
      issue: manual?.issue ?? stamp(listener?.monotonicNow ?? monotonicClock),
      fetchStatus: (
        query ? query.state.fetchStatus === "paused" : !onlineManager.isOnline()
      )
        ? "paused"
        : "fetching",
      outcome: result.promise,
      transportDone: transport.promise,
      cancel() {
        if (slot.current !== flight) return;
        void queryClient.cancelQueries({ queryKey: key, exact: true });
        cancelFlight(slot, flight);
      },
    };
    slot.current = flight;
    watchPromise(slot, flight, query);
    if (listener)
      queueMicrotask(() => {
        if (listeners.has(listener)) listener.onPassive(flight.ticket);
      });
    return flight;
  }

  function observeStart(query) {
    if (!recoveryQueryFns.has(query.options.queryFn)) return;
    const key = query.queryKey;
    const slot = slotFor(key);
    if (slot.current) {
      watchPromise(slot, slot.current, query);
      return;
    }
    // An enabled observer may be loading again while the retired transport
    // drains. Its query function will register only when a new GET can issue.
    if (!slot.draining.size) begin(slot, key, legOf(key), query);
  }

  cache.subscribe(({ type, query, action }) => {
    if (!legOf(query.queryKey)) return;
    const slot = slots.get(keyId(query.queryKey));
    if (type === "removed" && slot?.current?.query === query)
      cancelFlight(slot, slot.current);
    if (
      type === "observerRemoved" &&
      !query.getObserversCount() &&
      query.state.fetchStatus === "paused" &&
      !slot?.current?.owned &&
      !slot?.current?.signal &&
      recoveryQueryFns.has(query.options.queryFn)
    ) {
      // TanStack has not consumed a signal before an offline start. Retire a
      // queued observer on unmount so reconnect cannot send an orphaned GET.
      void query.cancel({ revert: true });
    }
    if (type !== "updated") return;
    if (action.type === "fetch" || action.type === "pause") {
      observeStart(query);
      return;
    }
    const flight = slot?.current;
    if (!flight || flight.query !== query) return;
    if (action.type === "success" && !action.manual) {
      // Cache hydration and imperative cache writes aren't read completions.
      if (flight.ran)
        finish(slot, flight, {
          kind: "success",
          data: flight.data,
          settledAt: query.state.dataUpdatedAt,
        });
      else cancelFlight(slot, flight);
    } else if (action.type === "error") {
      if (cancellation(action.error)) cancelFlight(slot, flight);
      else if (flight.ran)
        finish(slot, flight, {
          kind: "error",
          error: action.error,
          settledAt: query.state.errorUpdatedAt,
        });
      else cancelFlight(slot, flight);
    }
  });

  async function run(key, leg, signal, send) {
    const id = keyId(key);
    let draining;
    while (
      !signal.aborted &&
      (draining = slots.get(id)?.draining.values().next().value)
    ) {
      await draining.ticket.transportDone;
      // Let an owner waiting on the same barrier claim this fresh fetch first.
      // The observer's retryer then runs as that ticket, not a competing poll.
      await Promise.resolve();
    }
    if (signal.aborted) throw new CancelledError({ revert: true });
    const slot = slotFor(key);
    const query = cache.find({ queryKey: key, exact: true });
    const flight = slot.current ?? begin(slot, key, leg, query);
    watchPromise(slot, flight, query);
    if (flight.signal !== signal) {
      flight.unwatchSignal?.();
      const abort = () => cancelFlight(slot, flight);
      flight.signal = signal;
      signal.addEventListener("abort", abort, { once: true });
      flight.unwatchSignal = () => signal.removeEventListener("abort", abort);
    }
    flight.attempts += 1;
    flight.ran = true;
    try {
      flight.data = await send();
      return flight.data;
    } finally {
      flight.attempts -= 1;
      if (flight.finished && !flight.attempts) {
        slot.draining.delete(flight);
        flight.transport.resolve();
        release(slot);
      }
    }
  }

  return {
    run,
    stamp,
    newGeneration: () => ++generation,
    listen(scope, generationId, onPassive, clocks) {
      const legs = scope.kind === "list" ? ["list", "settings"] : [scope.kind];
      const listener = {
        generation: generationId,
        keys: new Set(legs.map((leg) => keyId(scopeKey(scope, leg)))),
        onPassive,
        ...clocks,
      };
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    pending(key) {
      const slot = slots.get(keyId(key));
      return (
        slot?.draining.values().next().value?.ticket ??
        slot?.current?.ticket ??
        null
      );
    },
    start(key, leg, manual, options) {
      const pending = this.pending(key);
      if (pending) return pending;
      const slot = slotFor(key);
      const flight = begin(slot, key, leg, null, manual);
      // Mark the existing key stale without starting a refetch. A future
      // hydration timestamp (or a clock rollback) must not return cache here.
      void queryClient.invalidateQueries({
        queryKey: key,
        exact: true,
        refetchType: "none",
      });
      void queryClient.fetchQuery({ ...options, staleTime: 0 }).then(
        () => {
          if (!flight.finished) cancelFlight(slot, flight);
        },
        (error) => {
          if (flight.finished) return;
          if (cancellation(error) || !flight.ran) cancelFlight(slot, flight);
          else
            finish(slot, flight, {
              kind: "error",
              error,
              settledAt: manual.now(),
            });
        },
      );
      return flight.ticket;
    },
    combineList(list, settings) {
      const { caps, candidates, cap } = list;
      const base = { caps, candidates, cap, offer: null };
      const primary = provenance.get(list);
      const joined = provenance.get(settings);
      if (
        !primary ||
        !joined?.view ||
        !settings.offer ||
        primary.workspaceId !== joined.workspaceId ||
        primary.generation !== joined.generation
      )
        return base;
      const offer = settings.offer;
      // Same scoped leg is necessary, but not sufficient when reusing an offer
      // accepted earlier: checked IDs must still reconcile with fresh caps.
      const valid = Object.entries(fieldKeys).every(([field, key]) => {
        const checked = offer.offeredIds[field];
        if (!checked) return true;
        const catalog = caps[key];
        const deviceRowsAgree = checked.every((id) =>
          catalog.some((row) => row.id === id && row.refusedBy !== "workspace"),
        );
        if (!deviceRowsAgree) return false;
        if (list.caps.createRefusal) return true;
        // Fresh caps own item availability. Retain saved membership across a
        // host availability change, but not across contradictory membership or fit.
        return catalog.every((row) => {
          const savedRow = settings.caps[key].find(
            (item) => item.id === row.id,
          );
          if (row.available === true && !checked.includes(row.id)) return false;
          return (
            !checked.includes(row.id) ||
            (savedRow && savedRow.minimumSizeId === row.minimumSizeId)
          );
        });
      });
      if (!valid) return base;
      return {
        caps: withRefusalCoverage(caps, offer),
        offer,
        candidates: recoveryCandidatesFor({
          caps: primary.caps,
          offer,
          settingsView: joined.view,
        }),
        cap,
      };
    },
  };
}

function registryFor(queryClient) {
  if (!registries.has(queryClient))
    registries.set(queryClient, createRegistry(queryClient));
  return registries.get(queryClient);
}

function sandboxReadOptions(queryClient, api, key, leg, recovery) {
  const send = ({ signal }) =>
    leg === "record" ? api.get(key[3], { signal }) : api[leg]({ signal });
  if (!recovery) return { queryKey: key, queryFn: send, retry };
  // Legacy observers retain TanStack's ordinary refetch behavior. Only reads
  // explicitly bound to a recovery owner participate in its transport barrier.
  const registry = registryFor(queryClient);
  const queryFn = async (context) => {
    // Let a same-turn StrictMode resubscription keep the logical flight.
    await Promise.resolve();
    const { signal } = context;
    return registry.run(key, leg, signal, () => send({ signal }));
  };
  recoveryQueryFns.add(queryFn);
  return { queryKey: key, queryFn, retry };
}

export function createRecoveryQuerySource({
  queryClient,
  api,
  now = wallClock,
  monotonicNow = monotonicClock,
}) {
  const registry = registryFor(queryClient);
  return {
    key: scopeKey,
    newGeneration: registry.newGeneration,
    stamp: () => registry.stamp(monotonicNow),
    listen: (scope, generation, onPassive) =>
      registry.listen(scope, generation, onPassive, { now, monotonicNow }),
    pending: registry.pending,
    combineList: registry.combineList,
    start(scope, generation, leg, issue) {
      const key = scopeKey(scope, leg);
      return registry.start(
        key,
        leg,
        { generation, issue, now },
        sandboxReadOptions(queryClient, api, key, leg, true),
      );
    },
  };
}
