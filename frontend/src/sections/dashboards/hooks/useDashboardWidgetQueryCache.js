import { useEffect, useState } from "react";

export const DASHBOARD_QUERY_STALE_TIME_MS = 60_000;
export const WIDGET_VIEWPORT_MARGIN_PX = 200;
export const WIDGET_VIEWPORT_ROOT_MARGIN = `${WIDGET_VIEWPORT_MARGIN_PX}px 0px`;

const CALENDAR_DAY_PRESETS = new Set(["today", "yesterday"]);

export function getCalendarDayCacheScope(queryConfig) {
  const timeRange = queryConfig?.time_range;
  const isCalendarDay =
    CALENDAR_DAY_PRESETS.has(timeRange?.preset) &&
    timeRange.custom_start == null &&
    timeRange.custom_end == null;
  if (!isCalendarDay) return "";
  const now = new Date();
  const year = now.getFullYear();
  const month = String(now.getMonth() + 1).padStart(2, "0");
  const day = String(now.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

export function dashboardWidgetQueryKey(querySignature, calendarDayScope = "") {
  return ["dashboards", "widget-query", querySignature, calendarDayScope];
}

export function getFreshCachedWidgetQuery(
  queryClient,
  queryKey,
  staleTimeMs = DASHBOARD_QUERY_STALE_TIME_MS,
) {
  const state = queryClient?.getQueryState?.(queryKey);
  if (!state || state.isInvalidated || state.data === undefined) return null;
  if (!(state.dataUpdatedAt > 0)) return null;
  const age = Date.now() - state.dataUpdatedAt;
  if (age < 0 || age >= staleTimeMs) return null;
  return state.data;
}

export function setCachedWidgetQuery(queryClient, queryKey, response) {
  queryClient?.setQueryData?.(queryKey, response);
}

export function invalidateCachedWidgetQuery(queryClient, queryKey) {
  queryClient?.removeQueries?.({ queryKey, exact: true });
}

function isElementNearViewport(el) {
  if (typeof el?.getBoundingClientRect !== "function") return true;
  const rect = el.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) return false;
  const viewportHeight =
    window.innerHeight || document.documentElement?.clientHeight || 0;
  const viewportWidth =
    window.innerWidth || document.documentElement?.clientWidth || 0;
  const nearVertical =
    rect.top <= viewportHeight + WIDGET_VIEWPORT_MARGIN_PX &&
    rect.bottom >= -WIDGET_VIEWPORT_MARGIN_PX;
  const nearHorizontal =
    viewportWidth === 0 ||
    (rect.left <= viewportWidth + WIDGET_VIEWPORT_MARGIN_PX &&
      rect.right >= -WIDGET_VIEWPORT_MARGIN_PX);
  return nearVertical && nearHorizontal;
}

function isFunctionalIntersectionObserver(observer) {
  return (
    typeof observer?.rootMargin === "string" ||
    Array.isArray(observer?.thresholds)
  );
}

export function useNearViewport(containerRef, enabled = true) {
  const [hasEnteredViewport, setHasEnteredViewport] = useState(() => {
    if (!enabled) return false;
    if (typeof window === "undefined") return true;
    return typeof window.IntersectionObserver !== "function";
  });

  useEffect(() => {
    if (!enabled || hasEnteredViewport) return undefined;
    const el = containerRef.current;
    if (!el) return undefined;

    if (isElementNearViewport(el)) {
      setHasEnteredViewport(true);
      return undefined;
    }

    if (
      typeof window === "undefined" ||
      typeof window.IntersectionObserver !== "function"
    ) {
      setHasEnteredViewport(true);
      return undefined;
    }

    let observer;
    try {
      observer = new window.IntersectionObserver(
        (entries) => {
          if (entries.some((entry) => entry.isIntersecting)) {
            setHasEnteredViewport(true);
            observer.disconnect();
          }
        },
        { rootMargin: WIDGET_VIEWPORT_ROOT_MARGIN },
      );
    } catch {
      setHasEnteredViewport(true);
      return undefined;
    }

    if (!isFunctionalIntersectionObserver(observer)) {
      observer.disconnect?.();
      setHasEnteredViewport(true);
      return undefined;
    }

    observer.observe(el);
    return () => observer.disconnect();
  }, [containerRef, enabled, hasEnteredViewport]);

  return hasEnteredViewport;
}
