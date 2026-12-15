import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  countOccurrences,
  isFindShortcut,
} from "src/sections/common/Find/findModel";

// Index only loaded data, not mounted DOM. Keep each field's source text so
// counts and the visible match use exactly the same representation, even when
// the normal preview hides attributes or renders input as Markdown/chat.
export function loadedTraceMatches(spans, query) {
  const matches = [];
  const seen = new Set();
  const visit = (entries) =>
    (entries || []).forEach((entry) => {
      const span = entry.observation_span || entry.observationSpan || entry;
      if (span.id && !seen.has(span.id)) {
        seen.add(span.id);
        const fields = {
          Name: span.name,
          Input: span.input,
          Output: span.output,
          Attributes: span.span_attributes || span.eval_attributes,
          Metadata: span.metadata,
        };
        Object.entries(fields).forEach(([field, value]) => {
          if (value == null) return;
          const text =
            typeof value === "string" ? value : JSON.stringify(value, null, 2);
          const count = countOccurrences(text, query);
          for (let occurrence = 0; occurrence < count; occurrence += 1) {
            matches.push({ spanId: span.id, field, text, occurrence });
          }
        });
      }
      visit(entry.children);
    });
  if (query.trim()) visit(spans);
  return matches;
}

export function useLoadedTraceFind({
  spans,
  traceId,
  enabled,
  containerRef,
  onSelectSpan,
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const [navigation, setNavigation] = useState(0);
  const matches = useMemo(
    () => loadedTraceMatches(spans, query),
    [spans, query],
  );
  const activeIndex = Math.min(index, Math.max(0, matches.length - 1));
  // Explicit navigation must reselect/reveal even when wrapping to the same
  // occurrence, or moving between occurrences in the same span.
  const match = useMemo(
    () =>
      enabled && open && matches[activeIndex]
        ? { ...matches[activeIndex], navigation }
        : null,
    [enabled, open, matches, activeIndex, navigation],
  );
  const inputRef = useRef(null);
  const close = useCallback(() => {
    setOpen(false);
    containerRef.current?.focus();
  }, [containerRef]);
  useEffect(() => {
    setOpen(false);
    setQuery("");
    setIndex(0);
  }, [traceId, enabled]);
  useEffect(() => {
    if (match) onSelectSpan(match.spanId);
  }, [match, onSelectSpan]);
  useEffect(() => {
    if (open) inputRef.current?.focus();
  }, [open]);
  useEffect(() => {
    if (!enabled) return undefined;
    const onKey = (event) => {
      const root = containerRef.current;
      const target =
        event.target === document ? document.activeElement : event.target;
      // Nested/portalled drawers own their own keyboard events. No last-click
      // fallback: once focus leaves this drawer, native Find remains native.
      if (
        !root?.contains(target) ||
        target.closest?.(".MuiDrawer-paper") !== root
      )
        return;
      if (event.key === "Escape" && open) {
        event.preventDefault();
        event.stopImmediatePropagation();
        close();
      } else if (isFindShortcut(event) && !event.defaultPrevented) {
        const editable = target.closest?.(
          'input, textarea, select, [contenteditable="true"], [role="textbox"]',
        );
        if (editable && target !== inputRef.current) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        setOpen(true);
        inputRef.current?.focus();
        inputRef.current?.select();
      }
    };
    // Run before generic document-level Find handlers in a containing panel.
    // Only an owned shortcut is stopped; compare and unrelated panels retain
    // their existing handlers.
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [enabled, containerRef, open, close]);
  return {
    open: enabled && open,
    query,
    inputRef,
    match,
    activeIndex,
    count: matches.length,
    show: () => setOpen(true),
    close,
    setQuery: (value) => {
      setQuery(value);
      setIndex(0);
    },
    next: () => {
      setIndex(matches.length ? (activeIndex + 1) % matches.length : 0);
      setNavigation((value) => value + 1);
    },
    prev: () => {
      setIndex(
        matches.length
          ? (activeIndex - 1 + matches.length) % matches.length
          : 0,
      );
      setNavigation((value) => value + 1);
    },
  };
}

export function useRevealFindSpan(
  spans,
  revealSpanId,
  setExpandedSet,
  setSearchQuery,
  revealRequest,
) {
  useEffect(() => {
    if (!revealSpanId) return;
    const ancestors = [];
    const find = (entries, path = []) =>
      (entries || []).some((entry) => {
        const id = (entry.observation_span || entry.observationSpan || entry)
          .id;
        if (id === revealSpanId) {
          ancestors.push(...path);
          return true;
        }
        return find(entry.children, [...path, id]);
      });
    if (find(spans)) {
      setSearchQuery("");
      setExpandedSet((previous) => new Set([...previous, ...ancestors]));
    }
  }, [spans, revealSpanId, setExpandedSet, setSearchQuery, revealRequest]);
}
