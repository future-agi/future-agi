import { useMemo, useRef } from "react";
import type { Exchange, TurnFind } from "./screenTypes";
import type { HighlightRange } from "./sessionView";

// The search in a conversation: over the turns that are loaded, in the words
// as they read. Its matches are numbered through the whole of it; the turns
// draw them (TurnFind). Pure but for what it keeps of the turns nothing
// changed for.

export interface Found {
  query: string;
  total: number;
  /** How often it was found, by the turn's place. */
  turns: Map<number, number>;
  /** What each turn draws, by its place; none for a turn without a match. */
  finds: Map<number, TurnFind>;
  /** What was typed is a trace's ID, or its beginning: that turn's place. */
  id: number | null;
}

const TRACE_ID = /^[0-9a-f]{6}[0-9a-f-]*$/i;
const bare = (id: string) => id.replace(/-/g, "").toLowerCase();

// Line breaks and doubled spaces count as one space, as one reads them.
function patternOf(query: string): RegExp {
  const word = query.trim().replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return new RegExp(word.replace(/\s+/g, "\\s+"), "giu");
}

// A reply without the signs of its Markdown, its code kept: for a phrase that
// runs across them. The length of a link's name is limited, so that a text
// full of brackets is read once and not once for each.
const asRead = (text: string) =>
  text
    .replace(/^ {0,3}(`{3,}|~{3,}).*$/gm, "")
    .replace(/!?\[([^\]\n]{0,300})\]\([^)\s]{0,2000}\)/g, "$1")
    .replace(/\*\*|__|`|^#+\s+/gm, "");

const placesIn = (text: string, pattern: RegExp): [number, number][] =>
  [...text.matchAll(pattern)].map((match) => [
    match.index ?? 0,
    (match.index ?? 0) + match[0].length,
  ]);

/**
 * Where a message holds what is searched for. A reply is searched as it is
 * written, and as it reads: words that run across bold, code or a link stand
 * together only there, and then their number is what counts, not their place.
 */
function matchesOf(
  text: string,
  pattern: RegExp,
  written: boolean,
): [number, number][] {
  const source = placesIn(text, pattern);
  if (written) return source;
  const read = placesIn(asRead(text), pattern);
  return read.length > source.length ? read : source;
}

interface Kept {
  query: string;
  raw: boolean;
  calls: boolean;
  matches: Map<number, [number, number][]>;
}

export function search(
  turns: Exchange[],
  query: string,
  {
    raw,
    current,
    callsOpen,
    kept = new WeakMap(),
    was = null,
  }: {
    raw: boolean;
    current: number | null;
    /** The turns whose tool calls are open: the others' are not searched. */
    callsOpen: ReadonlySet<number>;
    kept?: WeakMap<Exchange, Kept>;
    was?: Found | null;
  },
): Found {
  const word = query.trim();
  const found: Found = {
    query: word,
    total: 0,
    turns: new Map(),
    finds: new Map(),
    id: null,
  };
  if (!word) return found;
  if (TRACE_ID.test(word)) {
    const start = bare(word);
    const turn = turns.find((one) => bare(one.traceId ?? "").startsWith(start));
    if (turn) return { ...found, id: turn.index };
  }
  const pattern = patternOf(word);
  turns.forEach((turn) => {
    const calls = callsOpen.has(turn.index);
    let mine = kept.get(turn);
    if (
      !mine ||
      mine.query !== word ||
      mine.raw !== raw ||
      mine.calls !== calls
    ) {
      const matches = new Map<number, [number, number][]>();
      turn.messages.forEach((message, k) => {
        if (message.role === "tool" && !calls) return;
        const written = raw || message.role !== "agent";
        const places = matchesOf(message.text, pattern, written);
        if (places.length) matches.set(k, places);
      });
      mine = { query: word, raw, calls, matches };
      kept.set(turn, mine);
    }
    if (!mine.matches.size) return;
    const first = found.total;
    const ranges = new Map<number, HighlightRange[]>();
    mine.matches.forEach((places, message) => {
      ranges.set(
        message,
        places.map(([start, end]) => {
          const index = found.total;
          found.total += 1;
          return { start, end, index };
        }),
      );
    });
    const n = found.total - first;
    found.turns.set(turn.index, n);
    const here =
      current !== null && current >= first && current < found.total
        ? current
        : null;
    // The same object where nothing of it changed: the turn isn't drawn anew.
    const before = was?.finds.get(turn.index);
    const same =
      before?.query === word &&
      before.current === here &&
      was?.turns.get(turn.index) === n &&
      before.ranges.values().next().value?.[0]?.index === first;
    found.finds.set(
      turn.index,
      same ? before : { query: word, ranges, current: here },
    );
  });
  return found;
}

/** `current`: which match one is on, by its number; null before the first
 * step. More pages can come in meanwhile. */
export default function useFind(
  turns: Exchange[],
  query: string,
  {
    raw,
    current,
    callsOpen,
  }: { raw: boolean; current: number | null; callsOpen: ReadonlySet<number> },
): Found {
  const kept = useRef(new WeakMap<Exchange, Kept>());
  const was = useRef<Found | null>(null);
  return useMemo(() => {
    was.current = search(turns, query, {
      raw,
      current,
      callsOpen,
      kept: kept.current,
      was: was.current,
    });
    return was.current;
  }, [turns, query, raw, current, callsOpen]);
}
