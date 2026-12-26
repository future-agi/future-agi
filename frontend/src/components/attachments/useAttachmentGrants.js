import {
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { resolveAttachments } from "./client";
import { mediaContextGeneration, subscribeMediaContext } from "./mediaSession";

const MIN_USABLE_MS = 2000;
const RENEW_BEFORE_MS = 10000;

/**
 * Resolves gateway grants for at most 64 occurrences of one project.
 *
 * Nothing is requested until `enabled`. Grants are bound to the viewer and
 * the session, so they live in component state only (no query cache), keyed
 * by the tab's auth context: a token refresh, a logout or an organization
 * change drops every result of the old context and resolves again. With
 * `renew`, grants are resolved again shortly before the earliest expiry;
 * images do not renew, since a loaded image needs no more bytes. Retry asks
 * for a new media session, because a refused byte request may mean its
 * cookie is gone.
 *
 * @param {string} projectId
 * @param {Array<object>} requests F01 ResolveItem objects, in display order
 * @param {{enabled?: boolean, renew?: boolean}} [options]
 */
export default function useAttachmentGrants(
  projectId,
  requests,
  { enabled = true, renew = false } = {},
) {
  const requestKey = JSON.stringify(requests);
  // An opaque counter, never the bearer; it moves when the bearer or org does.
  const authContext = useSyncExternalStore(
    subscribeMediaContext,
    mediaContextGeneration,
  );
  const stateKey = `${authContext}|${projectId}|${enabled}|${requestKey}`;
  // Each result is tagged with the request it answers. A changed request
  // therefore never renders the old request's grants (or fetches their bytes
  // again) in the render before the effect below marks it loading.
  const [state, setState] = useState({
    key: null,
    status: "idle",
    results: [],
  });
  const [attempt, setAttempt] = useState(0);
  // The most recent Retry that a fresh media session has already served.
  const retried = useRef(0);

  useEffect(() => {
    // Only the run a Retry triggered asks for a new session. Later runs (a new
    // request, a context change, a renewal) reuse the tab's usable handle.
    let fresh = attempt > retried.current;
    retried.current = attempt;
    const items = JSON.parse(requestKey);
    if (!enabled || !items.length) {
      setState({ key: stateKey, status: "idle", results: [] });
      return undefined;
    }
    const controller = new AbortController();
    let timer;
    let stopped = false;
    const load = async () => {
      try {
        const options = { fresh };
        fresh = false;
        const results = await resolveAttachments(
          projectId,
          items,
          controller.signal,
          options,
        );
        if (stopped) return;
        setState({ key: stateKey, status: "ready", results });
        const expiries = results
          .filter((item) => item.status === "ready")
          .map((item) => Date.parse(item.expires_at));
        if (!renew || !expiries.length) return;
        const remaining = Math.min(...expiries) - Date.now();
        // Do not spin on a grant that is already about to run out.
        if (remaining < MIN_USABLE_MS) {
          setState({ key: stateKey, status: "unavailable", results: [] });
          return;
        }
        timer = setTimeout(
          load,
          Math.min(2147483647, Math.max(1000, remaining - RENEW_BEFORE_MS)),
        );
      } catch {
        if (!stopped)
          setState({ key: stateKey, status: "unavailable", results: [] });
      }
    };
    setState({ key: stateKey, status: "loading", results: [] });
    void load();
    return () => {
      stopped = true;
      clearTimeout(timer);
      controller.abort();
    };
  }, [stateKey, projectId, requestKey, enabled, renew, attempt]);

  const retry = useCallback(() => setAttempt((value) => value + 1), []);
  if (state.key !== stateKey) {
    const active = enabled && requests.length > 0;
    return { status: active ? "loading" : "idle", results: [], retry };
  }
  return { status: state.status, results: state.results, retry };
}
