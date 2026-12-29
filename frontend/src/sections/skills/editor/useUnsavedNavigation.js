import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { UNSAFE_NavigationContext, useLocation } from "react-router-dom";

import { useBeforeUnload } from "src/hooks/useBeforeUnload";
import { onPopBeforeRouter } from "src/utils/popBeforeRouter";

function toPath(to) {
  if (typeof to !== "string") return to || {};
  const [beforeHash, ...hash] = to.split("#");
  const [pathname, ...search] = beforeHash.split("?");
  return { ...(pathname && { pathname }), search: search.length ? `?${search.join("?")}` : "", hash: hash.length ? `#${hash.join("#")}` : "" };
}

/** The same page with only `owned` search params changed keeps the editor (and its edits) mounted. */
function sameView(from, to, owned) {
  if (!owned.length || (to.pathname ?? from.pathname) !== from.pathname || (to.hash || "") !== (from.hash || "")) return false;
  const before = new URLSearchParams(from.search);
  const after = new URLSearchParams(to.search || "");
  return [...new Set([...before.keys(), ...after.keys()])].every((key) => owned.includes(key) || JSON.stringify(before.getAll(key)) === JSON.stringify(after.getAll(key)));
}

/** BrowserRouter has no data-router blocker; intercept its navigator and native history. */
export default function useUnsavedNavigation(unsaved, { ownedParams = [] } = {}) {
  const { navigator } = useContext(UNSAFE_NavigationContext);
  const location = useLocation();
  const dirty = useRef(unsaved);
  dirty.current = unsaved;
  const here = useRef(location);
  here.current = location;
  const owned = useRef(ownedParams);
  owned.current = ownedParams;
  const page = useRef(null);
  const bypass = useRef(false);
  const index = useRef(window.history.state?.idx);
  const pending = useRef(null);
  const [blocked, setBlocked] = useState(false);
  useBeforeUnload(unsaved);

  useEffect(() => {
    index.current = window.history.state?.idx;
    page.current = { pathname: window.location.pathname, search: window.location.search, hash: window.location.hash };
    bypass.current = false;
  }, [location]);

  useEffect(() => {
    const originals = {};
    const wrappers = {};
    const block = (next) => {
      pending.current = next;
      setBlocked(true);
    };
    // Any step the guard lets through while the leave prompt is open (a same-view step, or one taken after the
    // edits were saved) moves the author to another entry. Drop the prompt (as Stay would) so a blocked
    // Back/Forward's relative step is never resumed from a different entry.
    const stay = () => {
      if (!pending.current) return;
      pending.current = null;
      setBlocked(false);
    };
    ["push", "replace", "go"].forEach((method) => {
      originals[method] = navigator[method];
      wrappers[method] = (...args) => {
        const next = () => originals[method].apply(navigator, args);
        const stays = method !== "go" && sameView(here.current, toPath(args[0]), owned.current);
        if (dirty.current && !bypass.current && !stays) block(next);
        else {
          stay();
          next();
        }
      };
      navigator[method] = wrappers[method];
    });

    let restoring = false;
    let resumePop = null;
    const onPop = (event) => {
      if (restoring) {
        event.stopImmediatePropagation();
        restoring = false;
        block(resumePop);
        return;
      }
      if (bypass.current) return;
      // Checked before `dirty`: an autosave that lands while the prompt is open must still drop it here.
      if (page.current && sameView(page.current, window.location, owned.current)) {
        stay();
        return;
      }
      if (!dirty.current) {
        stay();
        return;
      }
      const target = event.state?.idx;
      // Only intercept entries owned by BrowserRouter; document exits use beforeunload.
      if (typeof target !== "number" || typeof index.current !== "number") {
        stay();
        return;
      }
      const delta = target - index.current;
      if (!delta) return;
      event.stopImmediatePropagation();
      restoring = true;
      resumePop = () => window.history.go(delta);
      window.history.go(-delta);
    };
    const stopAsking = onPopBeforeRouter(onPop);
    return () => {
      Object.keys(originals).forEach((method) => {
        if (navigator[method] === wrappers[method]) navigator[method] = originals[method];
      });
      stopAsking();
    };
  }, [navigator]);

  return {
    blocked,
    cancel: () => { pending.current = null; setBlocked(false); },
    proceed: () => {
      bypass.current = true;
      setBlocked(false);
      pending.current?.();
      pending.current = null;
    },
    allow: useCallback((next) => { bypass.current = true; next(); }, []),
  };
}
