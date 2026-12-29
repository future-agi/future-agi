import { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";

export function parseUrlValue(value, defaultValue) {
  if (value === null) return defaultValue;

  try {
    // Try to parse as JSON first
    return JSON.parse(value);
  } catch {
    // If parsing fails, return as is (for simple strings)
    return value;
  }
}

export function stringifyUrlValue(value) {
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

const NO_PENDING_URL_UPDATE = Symbol("no-pending-url-update");

// A replaced entry of the history is the same step with another address: what
// was noted at it, as that a session is open there, stays. Read from the
// window, as the address is below.
const written = ({ replace }) => ({
  replace,
  ...(replace && { state: window.history.state?.usr }),
});

export function useUrlState(key, defaultValue) {
  const [searchParams, setSearchParams] = useSearchParams();
  const rawUrlValue = searchParams.get(key);

  // Track key + raw URL param alongside state so external searchParams
  // changes reflect on the same render instead of lagging by one commit.
  const [state, setState] = useState(() => ({
    key,
    rawUrlValue,
    value: parseUrlValue(rawUrlValue, defaultValue),
  }));
  const pendingInternalRawUrlRef = useRef(NO_PENDING_URL_UPDATE);

  let currentValue = state.value;
  if (state.key !== key) {
    currentValue = parseUrlValue(rawUrlValue, defaultValue);
    setState({ key, rawUrlValue, value: currentValue });
  } else if (state.rawUrlValue !== rawUrlValue) {
    const isPendingInternal =
      pendingInternalRawUrlRef.current !== NO_PENDING_URL_UPDATE &&
      pendingInternalRawUrlRef.current === rawUrlValue;
    if (isPendingInternal) {
      setState((prev) => ({ ...prev, rawUrlValue }));
    } else {
      currentValue = parseUrlValue(rawUrlValue, defaultValue);
      setState({ key, rawUrlValue, value: currentValue });
    }
  }

  const valueRef = useRef(currentValue);

  // Keep the latest setSearchParams / defaultValue in refs so setValue and
  // removeValue below can stay referentially stable across renders.
  // react-router recreates setSearchParams whenever the URL (searchParams)
  // changes; if setValue/removeValue depended on it directly, their identity
  // would churn on every URL write. Consumers that list these setters in an
  // effect dependency array (e.g. TraceDetailDrawerChild's setAnalysisExists
  // effect) would then re-run on every write, calling the setter again and
  // looping until React throws "Maximum update depth exceeded".
  const setSearchParamsRef = useRef(setSearchParams);
  setSearchParamsRef.current = setSearchParams;
  const defaultValueRef = useRef(defaultValue);
  defaultValueRef.current = defaultValue;

  // Update both state and URL.
  // Reads from `window.location.search` rather than the functional
  // setSearchParams form because react-router's prev arg in the functional
  // form doesn't reflect intermediate navigate() calls within the same
  // synchronous tick — when multiple useUrlState setters fire back-to-back
  // (e.g. setActiveTab → applyConfig → setCellHeight/etc), the later writes
  // clobber the earlier ones. window.location.search IS updated
  // synchronously by react-router's underlying history.replaceState, so
  // each setter merges with the latest URL state correctly.
  const setValue = useCallback(
    (newValue, options = { replace: true }) => {
      const nextValue =
        typeof newValue === "function" ? newValue(valueRef.current) : newValue;

      valueRef.current = nextValue;
      setState((prev) => ({ ...prev, value: nextValue }));

      const newSearchParams = new URLSearchParams(window.location.search);
      const nextUrlValue = stringifyUrlValue(nextValue);
      // An unchanged URL never re-runs the sync check, so clear any pending
      // marker to avoid swallowing the next external change (e.g. tab switch).
      if (newSearchParams.get(key) === nextUrlValue) {
        pendingInternalRawUrlRef.current = NO_PENDING_URL_UPDATE;
        return;
      }
      pendingInternalRawUrlRef.current = nextUrlValue;
      newSearchParams.set(key, nextUrlValue);
      setSearchParamsRef.current(newSearchParams, written(options));
    },
    [key],
  );

  const removeValue = useCallback(
    (options = { replace: true }) => {
      const newSearchParams = new URLSearchParams(window.location.search);
      if (newSearchParams.has(key)) {
        pendingInternalRawUrlRef.current = null;
        newSearchParams.delete(key);
        setSearchParamsRef.current(newSearchParams, written(options));
      } else {
        pendingInternalRawUrlRef.current = NO_PENDING_URL_UPDATE;
      }

      valueRef.current = defaultValueRef.current;
      setState((prev) => ({ ...prev, value: defaultValueRef.current }));
    },
    [key],
  );

  useEffect(() => {
    valueRef.current = currentValue;
    if (
      pendingInternalRawUrlRef.current !== NO_PENDING_URL_UPDATE &&
      pendingInternalRawUrlRef.current === rawUrlValue
    ) {
      pendingInternalRawUrlRef.current = NO_PENDING_URL_UPDATE;
    }
  }, [currentValue, rawUrlValue]);

  return [currentValue, setValue, removeValue];
}
