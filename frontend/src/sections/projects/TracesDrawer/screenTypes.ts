import type { ComponentType } from "react";
import type {
  CaptureCoverageApi,
  TopicDiagnosisApi,
  TopicExampleCardApi,
  TopicVerdictApi,
} from "src/generated/api-contracts/api.schemas";
import type { HighlightRange } from "./sessionView";

// What the parts of the session screen hand to each other.
//
// It is one screen wherever it opens. An opener passes which conversation, the
// list it came from and what can be done with it (SessionScreenProps), never
// whether there is a reading: the screen finds that out itself.
//
// The words come from the session query, for a run or a call that is no
// session from the transcript endpoint, and are the same rows for everything
// that draws them (Exchange). A reading is laid over them by trace id and by
// its quotes' text, never by a turn's number: the two count differently.
//
// reader/ draws a turn and the list of the turns, with or without a reading.
// reading/ holds what a reading says and is loaded with the reading only, so
// nothing in reader/ imports from it.

// ---- What an opener passes ----

/** What is read as one: a session, or one trace of a project whose topics
 * count runs or calls. */
export type ConversationUnit = "session" | "run" | "call";

/** A conversation's row in a topic's list or a card, with its reading. */
export type TopicRow = TopicExampleCardApi;

/** What is known of the conversation as a whole. null: not recorded, and left
 * out. */
export interface SessionFacts {
  startedAt: string | null;
  durationMs: number | null;
  traces: number | null;
  cost: number | null;
  tokens: number | null;
  userId: string | null;
  /** The cost is that of the requests that were captured, not of all. */
  observed?: boolean;
}

/** Something one can do with the conversation. With `to` it is a link. */
export interface ScreenAction {
  id: string;
  text: string;
  tip?: string;
  to?: string;
  busy?: boolean;
  onClick?(): void;
}

/** Remove from topic, where the opener does it itself so that its page
 * follows. Without it the claim does it by the reading's own topic. */
export interface Removal {
  run(id: string): Promise<unknown>;
  /** The topic it was moved out of while it is open here. */
  movedFrom: string | null;
  /** null: it can't be undone any more. */
  onUndo: (() => void) | null;
}

/** Why a conversation has no place in the list it was opened from
 * (`awayWords` says it): it was moved out of it, is not in the part that was
 * chosen, stands past the ones that are read, or never was in it. */
export type WalkAway = "" | "left" | "badly" | "past" | "range";

/** What the list of a walk gets from the screen that shows it. */
export interface WalkListProps {
  wide: boolean;
  /** Opens one and closes the list. */
  onPick(id: string): void;
  /** Shows one beside the list, which stays. */
  onShow(id: string): void;
  onClose(options?: { back?: boolean; undo?: boolean }): void;
  /** Hands over what J, K, Prev and Next do while the list is open. */
  register(move: ((step: number) => void) | null): void;
}

/** The list Prev and Next go through, known to the opener. */
export interface Walk {
  /** -1: not in this list; null: not known yet. */
  index: number | null;
  total: number;
  /** Where `index` is -1: why. The neighbours are those of its old place. */
  away?: WalkAway;
  /** The part of the list that was chosen, as it stands after "3 of 21". */
  which?: string;
  prevId: string | null;
  nextId: string | null;
  /** What Prev (-1) and Next (1) lead to, by name; "" while not known. */
  nameAt?(step: -1 | 1): string;
  /** With it there is a list to open. */
  rowAt?(index: number): TopicRow | null;
  show?(pages: number[]): void;
  List?: ComponentType<WalkListProps>;
  onOpen(id: string): void;
}

/** The default export of TracesDrawer.jsx. */
export interface SessionScreenProps {
  open: boolean;
  onClose(): void;
  projectId: string;
  /** Default "session". */
  unit?: ConversationUnit;
  /** The session's id; of a run or a call its trace id. */
  rowData: { session_id: string };
  /** What the opener's row knows already: it stands from the first paint. */
  facts?: SessionFacts | null;
  /** Where a link or a topic's row points. `turn` is only in links sent
   * before traces were named in them, and counts as the reading does. */
  at?: { traceId?: string; turn?: number };
  topic?: { id?: string; name: string; href?: string; lens?: string } | null;
  /** Its row in the topic's list: the claim before anything is loaded. */
  known?: TopicRow | null;
  /** The list it was opened from knows that it was read: the reading's place
   * is held from the first paint. */
  awaitsReading?: boolean;
  /** Which list Prev and Next go through, one of the two or none: the server
   * finds the neighbours in this context, ... */
  navigationContext?: object | null;
  /** ... or the opener knows them. */
  walk?: Walk | null;
  userIdForUserMode?: string;
  /** At the foot of the column. */
  actions?: ScreenAction[];
  /** In the menu only. */
  more?: ScreenAction[];
  removal?: Removal | null;
  /** `at`: the trace of the turn one is on. Left out: the session's own
   * address. */
  copyLink?(at: string | null): void;
  /** "narrow": beside the map's panel. "page": the session's own address. */
  width?: "wide" | "narrow" | "page";
}

// ---- The words ----

export interface ToolCall {
  name: string;
  /** A tool the agent called, or a step of the agent itself. */
  kind: "tool" | "step";
  failed: boolean;
  input: string;
  result: string;
  error: string;
}

export interface Message {
  /** "other": a third person on a recorded call. */
  role: "user" | "agent" | "tool" | "other";
  /** As it was sent, whole. What is long is cut where it is drawn. */
  text: string;
  tool?: ToolCall;
  /** The characters sent of a longer message (a run's or a call's). */
  cut?: number | null;
}

/** One trace of the conversation, shown as one turn. A recorded call is one
 * trace of many turns: one each time the caller speaks. */
export interface Exchange {
  traceId: string;
  /** Its place in the conversation, from 0, also where turns before it are not
   * loaded. The screen calls it by `index + 1`. */
  index: number;
  startedAt: string | null;
  latencyMs: number | null;
  cost: number | null;
  tokens: number | null;
  userId: string | null;
  evals: { name: string; result: string }[];
  /** The sides whose full text could not be read: what is there is a
   * shortened preview. */
  unavailable: ("input" | "output")[];
  /** null: not known, an older server. 0: there are none. */
  toolCount: number | null;
  failedToolCount: number | null;
  /** The names of those that failed, three at most; empty where the page's
   * query does not hold them. */
  failedTools: string[];
  /** The message of a run that failed, cut short, or "" where only that it
   * failed is known (the session query); null when it did not, or when that is
   * not known. */
  failure: string | null;
  messages: Message[];
}

/** Turns from one place to another, both of them included. */
export type Stretch = readonly [from: number, to: number];

/** What useSessionWords and useUnitWords give back. */
export interface SessionWords {
  /** "waiting" and "failed" are of the first page; "missing": the server knows
   * no such session here. */
  status: "waiting" | "ready" | "failed" | "missing";
  /** Every turn that is loaded, in the conversation's order. An object stays
   * the same when a page arrives, so what is drawn of it is kept. */
  exchanges: Exchange[];
  /** What is loaded: one stretch, or two with a gap between them. */
  loaded: Stretch[];
  /** How many turns there are; null while not known. */
  total: number | null;
  facts: SessionFacts | null;
  coverage: CaptureCoverageApi | null;
  /** The neighbours the server found for `navigationContext`, asked for after
   * the words. */
  neighbours: {
    state: "none" | "waiting" | "ready";
    prevId: string | null;
    nextId: string | null;
  };
  /** A page after the first one failed. */
  pageFailed: boolean;
  loadingMore: boolean;
  loadingAll: boolean;
  /** As many are loaded as the screen holds. */
  full: boolean;
  /** The next page of the first stretch. */
  loadNext(): void;
  /** The page that holds the turn at this place, as a stretch of its own. */
  loadAt(index: number): Promise<void>;
  /** Every page there is, up to the limit. */
  loadAll(): void;
  retry(): void;
}

// ---- The reading ----

/** A turn the reading or a person names: its number as the reading counts,
 * which is never shown, and its trace, by which the words are found. */
export interface NamedTurn {
  turn: number;
  traceId: string;
  startedAt: string | null;
  traceUrl: string | null;
}

export interface Reading {
  unitId: string;
  lens: string;
  outcome: TopicRow["outcome"];
  diagnosis: TopicDiagnosisApi;
  topic: { id: string; name: string; lens: string } | null;
  chips: TopicRow["chips"];
  named: NamedTurn[];
  /** What people say of it, the newest word first. */
  verdicts: TopicVerdictApi[];
  /** Whether the text of the conversation is not stored any more. */
  textMissing: boolean;
}

/** What useSessionReading gives back. `reading` is null for every reason there
 * is none, and nothing is said of it then: no right to see Topics, switched
 * off, not read, deleted, failed. */
export interface SessionReading {
  reading: Reading | null;
  /** It was asked for and is on its way. */
  waiting: boolean;
}

/** Words of a message that are underlined: a quote with its letter, a name or
 * number of the sentence (`door`), or what the user asked for (`bare`). */
export interface Mark {
  q: string;
  n: string | null;
  red: boolean;
  door?: boolean;
  bare?: boolean;
}

/** Where words stand: the turn's place and the message in it. */
export interface Place {
  index: number;
  traceId: string;
  message: number;
}

export interface Quote {
  /** "A", "B", "C", in the order of the conversation. */
  n: string;
  text: string;
  /** null: not found in the turns that are loaded, nothing more. */
  at: Place | null;
  /** The same words said again elsewhere. */
  also: Place[];
  /** Sign for sign, or by its letters only. */
  exact: boolean;
  /** It is from the reply that broke. */
  red: boolean;
  /** Nothing but a value that was replaced: it can't be searched for. */
  replaced: boolean;
}

/** What `readingOver(exchanges, reading)` finds: pure, and made again when a
 * page arrives. */
export interface ReadingOver {
  /** The reading found a failure. Without one nothing is red. */
  failed: boolean;
  quotes: Quote[];
  /** Where it broke. `index` is null while its turn is not loaded, `message`
   * where the turn holds no reply. `borneOut`: something in that turn supports
   * it. */
  broke: {
    traceId: string;
    index: number | null;
    message: number | null;
    borneOut: boolean;
  } | null;
  /** How many turns were looked through. */
  lookedIn: number;
  /** The first turn that began after the reading was made. */
  lateFrom: number | null;
  /** What it means for each turn that it says something of, by its place. */
  turns: Map<number, TurnOver>;
}

/** What a reading means for one turn. */
export interface TurnOver {
  /** By message. */
  marks: Map<number, Mark[]>;
  /** What stands above the reply that broke ("Broke here", "Broke here, by
   * Asha"), or null. `message` is null where the reply would be. */
  here: { message: number | null; text: string; red: boolean } | null;
}

// ---- What draws a turn, and the list of them ----

/** The search in one turn: the ranges by message, numbered through the whole
 * conversation, and which of them one is on. */
export interface TurnFind {
  query: string;
  ranges: Map<number, HighlightRange[]>;
  current: number | null;
}

/** The default export of reader/ReaderTurn. */
export interface TurnProps {
  exchange: Exchange;
  /** Its reply is read in full; folded it is one line. */
  open: boolean;
  /** Both sides as they were written. */
  raw: boolean;
  find: TurnFind | null;
  over: TurnOver | null;
  /** The tool calls once somebody opened them, with what they hold. */
  calls: ToolCall[] | null;
  onOpen(open: boolean): void;
  onCalls(open: boolean): void;
  onOpenTrace(): void;
  onCopyLink?(): void;
}

/** The one figure at the end of a line of the list. */
export type Figure = "duration" | "cost" | "tokens";

/** The list of the turns in the left column (reader/TurnList). */
export interface TurnListProps {
  exchanges: Exchange[];
  loaded: Stretch[];
  total: number | null;
  /** The turn one reads, by its place. */
  reading: number;
  figure: Figure | null;
  onFigure(figure: Figure): void;
  /** While a search runs: how often it was found, by the turn's place. */
  found: Map<number, number> | null;
  over: ReadingOver | null;
  onGo(index: number): void;
  onLoad(index: number): void;
  /** "Another turn": one chooses here where it broke. */
  onChoose?: ((index: number) => void) | null;
}
