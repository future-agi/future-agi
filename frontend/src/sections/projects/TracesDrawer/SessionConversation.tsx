import {
  memo,
  useEffect,
  useMemo,
  useRef,
  type ComponentType,
  type ReactNode,
} from "react";
import { Button } from "@mui/material";
import { isSpanLimitTraceError as isSpanLimitJs } from "src/api/project/trace-detail-error";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import { Press as PressJs } from "./reader/ReaderParts";
import ReaderTurnJs, { Run as RunJs } from "./reader/ReaderTurn";
import type {
  ConversationUnit,
  Exchange,
  ReadingOver,
  SessionWords,
  TurnFind,
  TurnProps,
} from "./screenTypes";
import { callsOf, type TraceDetailResult } from "./sessionView";

// The words of the conversation: every turn that is loaded, in order, a line
// where turns between two stretches are missing, the next ones as one scrolls,
// and what stands there while there are none.

// The JS parts, typed here for what this stream passes them.
const Press = PressJs as unknown as ComponentType<Record<string, unknown>>;
const ReaderTurn = ReaderTurnJs as unknown as ComponentType<
  // `shares`: its trace holds other turns as well.
  TurnProps & { shares?: boolean }
>;
const Run = RunJs as unknown as ComponentType<{
  from: number;
  to: number;
  place: "before" | "between" | "after";
  over: ReadingOver | null;
  onShow(from: number, to: number): void;
}>;
const isSpanLimit = isSpanLimitJs as (error: unknown) => boolean;

/** So near its end the words ask for the next page, in px. */
const NEAR_END = 400;

/** What can be done with a turn, by its place. The same object for as long as
 * the conversation is open. */
export interface TurnDeeds {
  open(index: number, open: boolean): void;
  calls(index: number, open: boolean): void;
  trace(index: number): void;
  link?(index: number): void;
}

interface TurnRowProps {
  exchange: Exchange;
  /** Another object when something of the turn changed that the others decide,
   * as whether its reply was given before: then it is drawn again. */
  made: unknown;
  projectId: string | undefined;
  open: boolean;
  raw: boolean;
  current: boolean;
  home: boolean;
  prior: boolean;
  shares: boolean;
  soft: boolean;
  find: TurnFind | null;
  callsOpen: boolean;
  over: ReadingOver | null;
  on: TurnDeeds;
}

// One turn with its tool calls, which are read only once somebody opens them:
// a long session never reads the detail of every trace.
const TurnRow = memo(function TurnRow({
  exchange,
  made: _made,
  projectId,
  callsOpen,
  over,
  on,
  ...view
}: TurnRowProps) {
  const { index, traceId } = exchange;
  // A recorded call holds its tools among its messages.
  const inline = exchange.messages.some((message) => message.tool);
  const { data, isError, error, refetch } = useGetTraceDetail(
    callsOpen && !inline ? traceId : null,
    { projectId },
  );
  const calls = useMemo(
    () =>
      data && callsOpen ? callsOf(data as unknown as TraceDetailResult) : null,
    [data, callsOpen],
  );
  let callsState: TurnProps["callsState"];
  if (callsOpen && !inline && !calls) {
    if (!isError) callsState = "loading";
    else callsState = isSpanLimit(error) ? "toomany" : "failed";
  }
  return (
    <ReaderTurn
      {...view}
      exchange={exchange}
      over={over?.turns.get(index) ?? null}
      calls={calls}
      callsState={callsState}
      callsOpen={callsOpen}
      onOpen={(next) => on.open(index, next)}
      onCalls={(next) => {
        // Pressed again after it failed it is asked for again.
        if (next && callsState === "failed") refetch();
        on.calls(index, next);
      }}
      onOpenTrace={() => on.trace(index)}
      onCopyLink={on.link ? () => on.link?.(index) : undefined}
    />
  );
});

const Grey = ({ width, height = 12 }: { width: string; height?: number }) => (
  <i className="sk" style={{ width, height }} />
);

/** What stands where the words will be: the lines of two turns. */
function WaitingWords({ unit }: { unit: ConversationUnit }) {
  return (
    <div
      className="col waiting"
      role="status"
      aria-busy="true"
      aria-label={`Loading ${unit}`}
      data-testid="session-conversation-loading"
    >
      <div className="headline">
        <Grey width="150px" height={10} />
      </div>
      <div className="ask">
        <i className="sk bubble" />
      </div>
      {["100%", "96%", "99%", "91%", "38%"].map((width) => (
        <Grey key={width} width={width} />
      ))}
      <div className="headline">
        <Grey width="150px" height={10} />
      </div>
      <div className="ask">
        <i className="sk bubble" style={{ width: 180 }} />
      </div>
      <Grey width="94%" />
      <Grey width="70%" />
    </div>
  );
}

/** What stands there instead of words, and what one can do about it. */
export function NoWords({
  title,
  children,
  action,
  ...props
}: {
  title: string;
  children?: ReactNode;
  action?: ReactNode;
  role?: string;
  "data-testid"?: string;
}) {
  return (
    <div className="col">
      <div className="gone" {...props}>
        <p className="lead">{title}</p>
        {children && <p>{children}</p>}
        {action}
      </div>
    </div>
  );
}

const notLoaded = (from: number, to: number) =>
  from === to
    ? `Turn ${from + 1} is not loaded.`
    : `Turns ${from + 1} to ${to + 1} are not loaded.`;

type Part =
  | { kind: "turn"; exchange: Exchange }
  | { kind: "run"; from: number; to: number }
  | { kind: "hole"; from: number; to: number };

// The loaded turns as the page shows them: those in it, the runs of those that
// are not in it yet, and the gaps between what is loaded.
function partsOf(exchanges: Exchange[], shown: ReadonlySet<number>): Part[] {
  const parts: Part[] = [];
  exchanges.forEach((exchange, k) => {
    const { index } = exchange;
    const before = exchanges[k - 1];
    const hole = before !== undefined && index > before.index + 1;
    if (hole) {
      parts.push({ kind: "hole", from: before.index + 1, to: index - 1 });
    }
    if (shown.has(index + 1)) {
      parts.push({ kind: "turn", exchange });
      return;
    }
    const last = parts.at(-1);
    if (last?.kind === "run") last.to = index;
    else parts.push({ kind: "run", from: index, to: index });
  });
  return parts;
}

export interface SessionConversationProps {
  words: SessionWords;
  /** What the conversation's model holds of a turn, by its place. */
  made(index: number): unknown;
  unit: ConversationUnit;
  projectId: string | undefined;
  wide: boolean;
  raw: boolean;
  /** The numbers of the turns that are in the page, and what adds to them. */
  shown: ReadonlySet<number>;
  onShow(from: number, to: number): void;
  /** The turn one reads, by its place. */
  reading: number;
  /** The number of the turn it opened at; null: at its beginning. */
  home: number | null;
  isOpen(index: number): boolean;
  callsOpen: ReadonlySet<number>;
  /** What each turn draws of the search. */
  finds: ReadonlyMap<number, TurnFind> | null;
  over: ReadingOver | null;
  /** The turns whose marks came while they were in sight, by their place. */
  soft: ReadonlySet<number> | null;
  on: TurnDeeds;
}

function SessionConversation({
  words,
  made,
  unit,
  projectId,
  wide,
  raw,
  shown,
  onShow,
  reading,
  home,
  isOpen,
  callsOpen,
  finds,
  over,
  soft,
  on,
}: SessionConversationProps) {
  const { exchanges, loaded, total, status, pageFailed, loadingMore } = words;
  const { full, loadingAll, retry } = words;
  const parts = useMemo(() => partsOf(exchanges, shown), [exchanges, shown]);

  const last = loaded.at(-1)?.[1] ?? -1;
  const rest = total !== null && last + 1 < total;
  // The next turns come in as one nears the end: those after the last one that
  // is here.
  const end = useRef<HTMLDivElement | null>(null);
  const next = useRef<() => void>(() => {});
  next.current = () => {
    if (!rest || full || loadingMore || loadingAll || pageFailed) return;
    // By its place: those after a second stretch are not the next page of the
    // first one, also once the two have met. One that fails is `pageFailed`.
    words.loadAt(last + 1).catch(() => {});
  };
  const more = status === "ready" && rest && !full;
  useEffect(() => {
    const el = end.current;
    if (!el || !more || typeof IntersectionObserver === "undefined") {
      return undefined;
    }
    const observer = new IntersectionObserver(
      ([entry]) => entry.isIntersecting && next.current(),
      {
        // The words scroll in one of two elements, by the screen's width.
        root: el.closest(wide ? ".talk" : ".sheet"),
        rootMargin: `0px 0px ${NEAR_END}px 0px`,
      },
    );
    observer.observe(el);
    return () => observer.disconnect();
    // A page that came in without filling the room asks for the next one.
  }, [more, wide, last]);

  // A recorded call is one trace of many turns: what is known of its trace is
  // not known of one of them.
  const sharing = useMemo(() => {
    const once = new Set<string>();
    const more = new Set<string>();
    exchanges.forEach(({ traceId }) => {
      (once.has(traceId) ? more : once).add(traceId);
    });
    return more;
  }, [exchanges]);

  if (status === "waiting") return <WaitingWords unit={unit} />;
  if (status === "failed") {
    return (
      <NoWords
        role="alert"
        title={`Couldn't load this ${unit}`}
        data-testid="session-conversation-error"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="medium"
            onClick={retry}
          >
            Retry
          </Button>
        }
      >
        {`Retry, or reopen the ${unit}.`}
      </NoWords>
    );
  }
  if (!exchanges.length) {
    const isSession = unit === "session";
    return (
      <NoWords
        title={
          isSession
            ? "No traces in this session"
            : `No messages in this ${unit}`
        }
        data-testid="session-conversation-empty"
      >
        {isSession && "Traces sent with this session.id appear here."}
      </NoWords>
    );
  }
  const first = exchanges[0].index;
  return (
    <div className="col">
      {parts.map((part) => {
        if (part.kind === "hole") {
          return (
            <div
              key={`hole-${part.from}`}
              className="hole"
              data-testid="session-hole"
            >
              <span>{notLoaded(part.from, part.to)}</span>
              {!full && (
                <Press
                  className="ref"
                  disabled={loadingAll}
                  onClick={words.loadAll}
                >
                  {loadingAll ? "Loading..." : "Load"}
                </Press>
              )}
            </div>
          );
        }
        if (part.kind === "run") {
          let place: "before" | "between" | "after" = "between";
          if (part.to === last) place = "after";
          if (part.from === first) place = "before";
          return (
            <Run
              key={`run-${part.from}`}
              from={part.from + 1}
              to={part.to + 1}
              place={place}
              over={over}
              onShow={onShow}
            />
          );
        }
        const { exchange } = part;
        const { index } = exchange;
        return (
          <TurnRow
            key={index}
            exchange={exchange}
            made={made(index)}
            projectId={projectId}
            open={isOpen(index)}
            raw={raw}
            current={index === reading}
            home={index + 1 === home}
            prior={home !== null && index + 2 === home}
            shares={sharing.has(exchange.traceId)}
            soft={soft?.has(index) ?? false}
            find={finds?.get(index) ?? null}
            callsOpen={callsOpen.has(index)}
            over={over}
            on={on}
          />
        );
      })}
      {pageFailed && (
        <p className="fail">
          {"Couldn't load more traces. "}
          <Press className="ref" onClick={retry}>
            Retry
          </Press>
        </p>
      )}
      {more && !pageFailed && (
        <div
          className="more1"
          {...(loadingMore && {
            role: "status",
            "aria-label": "Loading more traces",
            "data-testid": "session-conversation-loading-more",
          })}
        >
          <div className="waiting">
            <div className="ask">
              <i className="sk bubble" />
            </div>
            <Grey width="96%" />
            <Grey width="72%" />
          </div>
        </div>
      )}
      {rest && full && (
        <p className="fail">
          {`${notLoaded(last + 1, (total ?? 0) - 1)} This screen holds ${exchanges.length} traces at a time.`}
        </p>
      )}
      <div ref={end} aria-hidden="true" />
    </div>
  );
}

export default memo(SessionConversation);
