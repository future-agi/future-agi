import {
  useCallback,
  useContext,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import {
  UNSAFE_LocationContext,
  UNSAFE_NavigationContext,
  useLocation,
} from "react-router-dom";

// Report only a boolean; draft values never leave their form for navigation.
export function useReportConnectorDraft(report, dirty) {
  useLayoutEffect(() => {
    report?.(dirty);
  }, [report, dirty]);
  useLayoutEffect(() => () => report?.(false), [report]);
}

function currentEntry() {
  const { idx, key } = window.history.state || {};
  return { idx, key, href: window.location.href };
}

function matchEntry(left, right) {
  return (
    left.idx === right.idx && left.key === right.key && left.href === right.href
  );
}

function preventUnload(event) {
  event.preventDefault();
  // Older browsers require returnValue as well. The browser supplies its own copy.
  event.returnValue = true;
}

// BrowserRouter has no data-router blocker. While Connectors is mounted,
// intercept its router's push/replace (including Console links and alias
// replacements). Capture native POP before the router sees it: traverse back
// to the drawer's entry without pushing, preserving the actual Forward stack.
// This is intentionally tied to BrowserRouter's indexed same-document history;
// a document exit/reload is instead handled by beforeunload.
export function useConnectorNavigationGuard(onDiscard) {
  const { navigator } = useContext(UNSAFE_NavigationContext);
  const location = useLocation();
  const anchor = useRef(null);
  const returning = useRef(null);
  const pending = useRef(null);
  const drafts = useRef({ key: false, oauth: false });
  const [dirtyKind, setDirtyKind] = useState(null);
  const [reviewKind, setReviewKind] = useState(null);
  const reportDraft = useCallback((kind, dirty) => {
    const current = drafts.current;
    current[kind] = dirty;
    setDirtyKind(current.oauth ? "oauth" : current.key ? "key" : null);
  }, []);
  const reportKey = useCallback(
    (dirty) => reportDraft("key", dirty),
    [reportDraft],
  );
  const reportOAuth = useCallback(
    (dirty) => reportDraft("oauth", dirty),
    [reportDraft],
  );

  const requestNavigation = useCallback((go) => {
    const { key, oauth } = drafts.current;
    if (!key && !oauth) {
      go();
      return;
    }
    if (pending.current) return;
    pending.current = go;
    setReviewKind(oauth ? "oauth" : "key");
  }, []);

  const keepEditing = useCallback(() => {
    pending.current = null;
    setReviewKind(null);
  }, []);

  const discard = useCallback(() => {
    const go = pending.current;
    if (!go) return;
    keepEditing();
    drafts.current = { oauth: false, key: false };
    setDirtyKind(null);
    onDiscard();
    if (returning.current) returning.current.resume = go;
    else go();
  }, [keepEditing, onDiscard]);

  useLayoutEffect(() => {
    anchor.current = currentEntry();
  }, [location]);

  useLayoutEffect(() => {
    if (!dirtyKind && pending.current) keepEditing();
  }, [dirtyKind, keepEditing]);

  useLayoutEffect(() => {
    if (!dirtyKind) return undefined;
    window.addEventListener("beforeunload", preventUnload);
    return () => window.removeEventListener("beforeunload", preventUnload);
  }, [dirtyKind]);

  useLayoutEffect(() => {
    const { push, replace } = navigator;
    const guardedPush = (...args) =>
      requestNavigation(() => push.apply(navigator, args));
    const guardedReplace = (...args) =>
      requestNavigation(() => replace.apply(navigator, args));
    navigator.push = guardedPush;
    navigator.replace = guardedReplace;

    const handlePop = (event) => {
      if (!drafts.current.key && !drafts.current.oauth && !returning.current)
        return;
      const from = anchor.current;
      const to = currentEntry();
      let trip = returning.current;
      if (matchEntry(from, to)) {
        if (!trip) return;
        event.stopImmediatePropagation();
        window.clearTimeout(trip.timer);
        returning.current = null;
        trip.resume?.();
        return;
      }
      event.stopImmediatePropagation();
      const delta =
        typeof from.idx === "number" &&
        typeof to.idx === "number" &&
        to.idx !== from.idx
          ? to.idx - from.idx
          : // An older same-document entry may predate BrowserRouter's index.
            -1;
      if (!trip) {
        trip = { timer: null, resume: null };
        returning.current = trip;
        requestNavigation(() => window.history.go(delta));
      }
      // Coalesce Back events arriving before we start the compensating move.
      window.clearTimeout(trip.timer);
      trip.timer = window.setTimeout(() => window.history.go(-delta), 0);
    };
    window.addEventListener("popstate", handlePop, true);
    return () => {
      window.removeEventListener("popstate", handlePop, true);
      window.clearTimeout(returning.current?.timer);
      returning.current = null;
      if (navigator.push === guardedPush) navigator.push = push;
      if (navigator.replace === guardedReplace) navigator.replace = replace;
    };
  }, [navigator, requestNavigation]);

  return {
    reportKey,
    reportOAuth,
    requestNavigation,
    reviewKind,
    keepEditing,
    discard,
  };
}

// Generic dirty-form navigation guard for gateway configuration screens
// (Fallbacks, Auto routing). Safe when rendered outside a Router in unit tests.
export function useUnsavedNavigationGuard(dirty, onDiscard) {
  const navCtx = useContext(UNSAFE_NavigationContext);
  const locCtx = useContext(UNSAFE_LocationContext);
  const navigator = navCtx?.navigator;
  const location = locCtx?.location;
  const anchor = useRef(null);
  const returning = useRef(null);
  const pending = useRef(null);
  const dirtyRef = useRef(Boolean(dirty));
  dirtyRef.current = Boolean(dirty);
  const [open, setOpen] = useState(false);

  const requestNavigation = useCallback((go) => {
    if (!dirtyRef.current) {
      go();
      return;
    }
    if (pending.current) return;
    pending.current = go;
    setOpen(true);
  }, []);

  const keepEditing = useCallback(() => {
    pending.current = null;
    setOpen(false);
  }, []);

  const discard = useCallback(() => {
    const go = pending.current;
    keepEditing();
    dirtyRef.current = false;
    onDiscard?.();
    if (!go) return;
    if (returning.current) returning.current.resume = go;
    else go();
  }, [keepEditing, onDiscard]);

  useLayoutEffect(() => {
    anchor.current = currentEntry();
  }, [location]);

  useLayoutEffect(() => {
    if (!dirty && pending.current) keepEditing();
  }, [dirty, keepEditing]);

  useLayoutEffect(() => {
    if (!dirty) return undefined;
    window.addEventListener("beforeunload", preventUnload);
    return () => window.removeEventListener("beforeunload", preventUnload);
  }, [dirty]);

  useLayoutEffect(() => {
    if (!navigator) return undefined;
    const { push, replace } = navigator;
    const guardedPush = (...args) =>
      requestNavigation(() => push.apply(navigator, args));
    const guardedReplace = (...args) =>
      requestNavigation(() => replace.apply(navigator, args));
    navigator.push = guardedPush;
    navigator.replace = guardedReplace;

    const handlePop = (event) => {
      if (!dirtyRef.current && !returning.current) return;
      const from = anchor.current;
      const to = currentEntry();
      let trip = returning.current;
      if (matchEntry(from, to)) {
        if (!trip) return;
        event.stopImmediatePropagation();
        window.clearTimeout(trip.timer);
        returning.current = null;
        trip.resume?.();
        return;
      }
      event.stopImmediatePropagation();
      const delta =
        typeof from?.idx === "number" &&
        typeof to?.idx === "number" &&
        to.idx !== from.idx
          ? to.idx - from.idx
          : -1;
      if (!trip) {
        trip = { timer: null, resume: null };
        returning.current = trip;
        requestNavigation(() => window.history.go(delta));
      }
      window.clearTimeout(trip.timer);
      trip.timer = window.setTimeout(() => window.history.go(-delta), 0);
    };
    window.addEventListener("popstate", handlePop, true);
    return () => {
      window.removeEventListener("popstate", handlePop, true);
      window.clearTimeout(returning.current?.timer);
      returning.current = null;
      if (navigator.push === guardedPush) navigator.push = push;
      if (navigator.replace === guardedReplace) navigator.replace = replace;
    };
  }, [navigator, requestNavigation]);

  return { open, keepEditing, discard };
}
