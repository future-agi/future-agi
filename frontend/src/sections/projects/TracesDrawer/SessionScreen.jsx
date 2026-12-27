import React, {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { flushSync } from "react-dom";
import PropTypes from "prop-types";
import { Box, Button, Popover } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useParams } from "react-router";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import TraceDetailDrawerV2 from "src/components/traceDetail/TraceDetailDrawerV2";
import AddLabelDrawer from "src/components/traceDetailDrawer/AddLabelDrawer";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { paths } from "src/routes/paths";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import { copyToClipboard } from "src/utils/utils";
import { userPageLink } from "../Insights/insightsLinks";
import { readerSx } from "./reader/readerStyles";
import { cap } from "./reader/words";
import { AnnotationForm } from "./SessionAnnotations";
import SessionBar from "./SessionBar";
import SessionBody from "./SessionBody";
import { NoWords } from "./SessionConversation";
import { useSessionEvals } from "./SessionEvalsList";
import { useScreenChoices } from "./screenChoices";
import { screenSx } from "./screenStyles";
import { asPlainText, count, detailsOf } from "./screenWords";
import useAnswers from "./useAnswers";
import useSessionWords from "./useSessionWords";
import { useTraceDrawerStore } from "./useTraceDrawerStore";

// The session screen: the same wherever it opens, in a drawer beside the page
// one came from (TracesDrawer), or as a page of its own. The opener says which
// session, the list Prev and Next go through, and what can be done with it.

const AddDataset = lazy(
  () => import("src/components/traceDetailDrawer/addToDataset/add-dataset"),
);

// Two columns or one, by the screen's own width, never the window's.
const WIDE = 900;
const SLIM = 560;
const TIGHT = 440;

function useWidth(root) {
  const [width, setWidth] = useState(() =>
    typeof window === "undefined" ? 1037 : Math.min(1037, window.innerWidth),
  );
  useLayoutEffect(() => {
    const look = () => {
      if (root.current?.clientWidth) setWidth(root.current.clientWidth);
    };
    look();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(look);
    observer.observe(root.current);
    return () => observer.disconnect();
  }, [root]);
  return width;
}

const typing = (el) =>
  /^(INPUT|TEXTAREA|SELECT)$/.test(el?.tagName) || el?.isContentEditable;
// Another drawer lies over this one (an open trace, a label's drawer): this
// one is hidden then, and its keys are not its own.
const isCovered = (el) => !el || getComputedStyle(el).visibility === "hidden";
const hasDialog = () =>
  Boolean(document.querySelector(".MuiModal-root:not(.MuiModal-hidden)"));

const NO_ACTIONS = [];

const SessionScreen = React.forwardRef(function SessionScreen(
  {
    open = true,
    onClose,
    projectId: projectIdProp,
    unit = "session",
    rowData,
    facts: known = null,
    at = null,
    topic = null,
    navigationContext,
    walk = null,
    onShow,
    userIdForUserMode,
    actions = NO_ACTIONS,
    more = NO_ACTIONS,
    copyLink = null,
    width = "wide",
    // The drawer around it: `{on, toggle}`, and what it keeps of the screen
    // while it is hidden.
    fullWidth = null,
    memory = null,
    children,
  },
  ref,
) {
  const root = useRef(null);
  const body = useRef(null);
  const moreRef = useRef(null);
  const wideness = useWidth(root);
  const wide = wideness >= WIDE;
  // What is in the screen measures it, so it comes once the screen is there:
  // still before anything is painted.
  const [isThere, setIsThere] = useState(false);
  useLayoutEffect(() => setIsThere(true), []);
  const { projectId: routeProject, observeId } = useParams();
  const projectId = projectIdProp || routeProject || observeId;
  const { currentWorkspaceDisplayName } = useWorkspace();
  const { canEdit } = useObserveProjectPermissions();

  // ---- Which session ----
  // Prev and Next go on from the one it was opened with, until another one is
  // opened: a click in the list behind counts also on the row it came from.
  const opening = `${rowData?.session_id}:${rowData?.opened ?? ""}`;
  const [moved, setMoved] = useState({ opening, id: null });
  const sessionId =
    (moved.opening === opening && moved.id) || rowData?.session_id;
  const words = useSessionWords({
    sessionId,
    navigationContext,
    userId: userIdForUserMode,
    open,
  });
  const { drawn, exchanges, readAhead, status } = words;

  // The page behind marks the row of the one that is shown.
  useEffect(() => {
    if (open) onShow?.(sessionId);
  }, [open, onShow, sessionId]);

  // ---- The words on their way ----
  // What the opener's row knows stands from the first paint.
  const isFirst = sessionId === rowData?.session_id;
  const facts = words.facts ?? (isFirst ? known : null);

  // ---- Prev and Next ----
  const { neighbours } = words;
  const near = useMemo(() => {
    if (walk) {
      return {
        prevId: walk.prevId,
        nextId: walk.nextId,
        waiting: walk.index === null,
      };
    }
    return neighbours.state === "none"
      ? null
      : {
          prevId: neighbours.prevId,
          nextId: neighbours.nextId,
          waiting: neighbours.state === "waiting",
        };
    // The object is another one in every drawing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [walk, neighbours.state, neighbours.prevId, neighbours.nextId]);
  // Whether the words take the focus once they are there.
  const takesFocus = useRef(false);
  const walked = useRef(false);
  const goTo = (id, stay) => {
    walked.current = true;
    takesFocus.current = !stay;
    // Until its words are there the screen itself holds it, so that a key
    // pressed meanwhile is not the page's.
    if (!stay) root.current?.focus({ preventScroll: true });
    setTrace(null);
    if (walk) walk.onOpen(id);
    else setMoved({ opening, id });
  };
  // A step asked for before the neighbours are known is taken once they are.
  const wanted = useRef(null);
  const step = (way, stay = false) => {
    const id = way > 0 ? near?.nextId : near?.prevId;
    if (id) goTo(id, stay);
    else if (near?.waiting) wanted.current = { way, stay, sessionId };
  };
  useEffect(() => {
    const want = wanted.current;
    if (!want || near?.waiting) return;
    wanted.current = null;
    if (want.sessionId === sessionId) step(want.way, want.stay);
    // Only when the neighbours come in.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [near]);
  // The next one is read ahead: where the opener has the list, and for
  // whoever has gone to another one already.
  const nextId = near?.nextId;
  useEffect(() => {
    if (drawn && nextId && (walk || walked.current)) readAhead(nextId);
  }, [drawn, nextId, walk, readAhead]);

  // ---- What is switched on ----
  const [tab, setTab] = useState(memory?.tab ?? "words");
  useEffect(() => {
    if (memory && open) memory.tab = tab;
  }, [memory, open, tab]);
  const [finding, setFinding] = useState(false);
  const [query, setQuery] = useState("");
  const [timeline, setTimeline] = useState(false);
  const [keysAnchor, setKeysAnchor] = useState(null);
  const [sharing, setSharing] = useState(false);
  const { viewType, setViewType } = useTraceDrawerStore();
  const raw = viewType === "raw";
  const setRaw = (on) => {
    const change = () => setViewType(on ? "raw" : "markdown");
    if (tab === "words" && body.current) body.current.keep(change);
    else change();
  };
  const [live, setLive] = useState("");
  // The same words again are said again only when they differ somewhere.
  const say = useCallback(
    (text) => setLive((was) => (was === text ? `${text}\u00a0` : text)),
    [],
  );

  // ---- Annotations ----
  // The form stays open from session to session; from Observe's Sessions also
  // the next time.
  const isObserve = navigationContext !== undefined;
  const { annotating, setAnnotating } = useScreenChoices();
  const [labelling, setLabelling] = useState(isObserve && annotating);
  const [adding, setAdding] = useState(false);
  const canAnswer = unit === "session" && canEdit && Boolean(projectId);
  const answers = useAnswers({
    sessionId,
    projectId,
    canEdit: canAnswer,
    ready: drawn,
    wanted: labelling,
  });
  const { labels } = answers;
  const label = (on) => {
    const change = () => {
      setLabelling(on);
      if (isObserve) setAnnotating(on);
    };
    if (body.current) body.current.keep(change);
    else change();
    if (!on) body.current?.focusWords();
  };
  // Without labels a small box at the button says what one is. It is never
  // remembered: there is nothing to answer.
  const noLabels = labelling && labels !== null && labels.length === 0;
  const closeNoLabels = () => {
    setLabelling(false);
    if (isObserve) setAnnotating(false);
  };
  const showsForm =
    canAnswer && labelling && Boolean(labels?.length) && status !== "missing";

  // ---- Evals: how many there are, asked for once after the words ----
  const { data: evalPages } = useSessionEvals(sessionId, {
    enabled: unit === "session" && drawn,
  });
  const evalCount =
    (evalPages?.pages[0]?.total ?? 0) +
    exchanges.reduce((sum, turn) => sum + turn.evals.length, 0);

  // ---- An open trace, over the screen ----
  // It keeps its content while it slides out.
  const [trace, setTrace] = useState(null);
  const { data: traceDetail } = useGetTraceDetail(
    trace?.open ? trace.traceId : null,
    { projectId },
  );
  const openTrace = (index) => {
    const turn = exchanges.find((one) => one.index === index);
    if (turn) setTrace({ traceId: turn.traceId, open: true });
  };

  // ---- Links ----
  const linkTo = (index) => {
    const turn =
      index === null
        ? null
        : exchanges.find((one) => one.index === index) ?? null;
    if (copyLink) copyLink(turn?.traceId ?? null);
    else {
      const address = paths.dashboard.observeSession(projectId, sessionId, {
        traceId: turn?.traceId,
        // Below the first page its number finds the turn without reading all
        // that stands before it.
        turn: turn && turn.index >= 10 ? turn.index + 1 : null,
      });
      copyToClipboard(`${window.location.origin}${address}`);
    }
    const said = turn ? `Link to turn ${turn.index + 1} copied` : "Link copied";
    if (!copyLink) enqueueSnackbar(said, { variant: "success" });
    say(said);
  };
  const copy = (text, said) => {
    copyToClipboard(text);
    enqueueSnackbar(said, { variant: "success" });
    say(said);
  };

  // ---- Add to dataset: the traces of the whole session ----
  const [dataset, setDataset] = useState(null);
  const collecting = dataset?.sessionId === sessionId && !dataset.open;
  const whole = words.full || exchanges.length >= (words.total ?? 0);
  useEffect(() => {
    if (!collecting) return;
    if (whole || words.pageFailed) {
      setDataset({
        sessionId,
        open: true,
        traces: exchanges.map(({ traceId }) => traceId),
        of: words.total,
      });
    } else words.loadAll();
    // Goes on when the pages are in.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [collecting, whole, words.pageFailed]);

  const screenActions = [
    ...(canAnswer
      ? [
          {
            id: "annotate",
            text: "Annotate",
            tip: "Answer this project's labels (A)",
            count: answers.given.filter((one) => one.who === "you").length,
            onClick: () => label(!labelling),
          },
        ]
      : []),
    ...(canEdit && unit === "session" && exchanges.length > 0
      ? [
          {
            id: "dataset",
            text: "Add to dataset",
            tip: "Adds the traces of this session to a dataset",
            busy: collecting,
            onClick: () => setDataset({ sessionId, open: false }),
          },
        ]
      : []),
    ...actions,
  ];

  // ---- What is kept of each session while the screen is open ----
  const kept = useRef(new Map());
  const heldKey = `${sessionId}-${wide}`;
  if (!kept.current.has(heldKey)) {
    kept.current.set(heldKey, { place: {}, turns: new Map() });
  }

  // ---- Focus ----
  // The part that scrolls holds it after opening and after every change of
  // session: then Space, Page Down, the arrows, Home and End move the words
  // with no code of ours.
  const isReady = status !== "waiting";
  useEffect(() => {
    if (!isReady || !takesFocus.current || showsForm) return;
    takesFocus.current = false;
    body.current?.focusWords();
  }, [isReady, sessionId, showsForm]);
  const toWords = useRef(null);
  toWords.current = () => {
    takesFocus.current = !isReady;
    if (isReady) body.current?.focusWords();
    else root.current?.focus({ preventScroll: true });
  };
  useImperativeHandle(
    ref,
    () => ({
      /** The words take the focus, at once or when they are there. */
      focusWords: () => toWords.current(),
    }),
    [],
  );
  const total = words.total ?? 0;
  useEffect(() => {
    if (!drawn || !walked.current) return;
    setLive(
      `${walk && walk.index >= 0 ? `${walk.index + 1} of ${walk.total}: ` : ""}${cap(unit)}, ${count(total, "turn")}`,
    );
    // Once for each session that is gone to.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [drawn, sessionId]);

  // ---- Keys ----
  const find = () => {
    if (tab !== "words") flushSync(() => setTab("words"));
    if (finding) {
      root.current
        ?.querySelector("[data-testid='session-search-input']")
        ?.focus({ preventScroll: true });
    } else setFinding(true);
  };
  const closeFind = () => {
    const change = () => {
      setFinding(false);
      setQuery("");
    };
    if (body.current) body.current.keep(change);
    else change();
    root.current?.querySelector("[data-find]")?.focus({ preventScroll: true });
  };
  const onKey = (event) => {
    const { target } = event;
    const box = root.current;
    if (!open || !box || event.defaultPrevented || isCovered(box)) return;
    if (hasDialog()) return;
    const take = () => {
      event.preventDefault();
      event.stopPropagation();
    };
    const key = event.key.toLowerCase();
    if (key === "escape") {
      if (tab === "words" && finding) closeFind();
      else if (typing(target)) target.closest("[data-field]")?.focus();
      else if (showsForm) label(false);
      // A page of its own is left with the browser, not by one key too many.
      else if (onClose && width !== "page") onClose();
      else return;
      take();
      return;
    }
    if (event.altKey || event.ctrlKey || event.metaKey || typing(target)) {
      return;
    }
    if (event.key === "?") {
      take();
      setKeysAnchor(moreRef.current);
      return;
    }
    if (key === "j" || key === "k") {
      const way = key === "j" ? 1 : -1;
      if (event.shiftKey) {
        take();
        if (tab !== "words") flushSync(() => setTab("words"));
        body.current?.turnStep(way);
      } else if (near) {
        take();
        step(way);
      }
      return;
    }
    if (event.shiftKey && key !== " ") return;
    if (key === "/" && exchanges.length) {
      take();
      find();
    } else if (key === "o" && exchanges.length && tab === "words") {
      take();
      openTrace(body.current?.reading() ?? 0);
    } else if (key === "a" && canAnswer && drawn) {
      take();
      label(!labelling);
    } else moveWords(event, key, take);
  };
  // The keys that scroll reach the words also from the bar and from a column
  // that does not scroll itself.
  const moveWords = (event, key, take) => {
    const box = body.current?.scroller();
    if (!box) return;
    const { target } = event;
    const end = { home: -1, end: 1 }[key];
    if (target.closest?.(".turns ol, .rail ol, .ann, [role='tablist'], pre")) {
      return;
    }
    if (end && body.current.toEnd(end)) {
      take();
      return;
    }
    if (box.contains(target)) return;
    const column = target.closest?.(".read");
    if (column && column.scrollHeight > column.clientHeight + 2) return;
    // On a button Space is the button's.
    if (key === " " && target.closest?.("button, a, summary")) return;
    const by = {
      " ": box.clientHeight * (event.shiftKey ? -0.9 : 0.9),
      pagedown: box.clientHeight * 0.9,
      pageup: -box.clientHeight * 0.9,
      arrowdown: 40,
      arrowup: -40,
      home: -1e7,
      end: 1e7,
    }[key];
    if (by === undefined) return;
    take();
    box.scrollBy?.({ top: by });
  };
  // The page behind is alive, and has keys of its own. Those pressed in the
  // screen never reach it, also the ones that mean nothing here; while the
  // focus is in the page all of them are its own.
  const onKeyInside = (event) => {
    if (!root.current?.contains(event.target)) return;
    onKey(event);
    const isPlain = !event.ctrlKey && !event.metaKey && !event.altKey;
    if (isPlain && event.key.length === 1) event.stopPropagation();
  };
  // With the focus nowhere, as after what held it is gone, a key is the
  // screen's first and the page's second.
  const newest = useRef(onKey);
  newest.current = onKey;
  useEffect(() => {
    const listener = (event) => {
      if (event.target === document.body) newest.current(event);
    };
    document.addEventListener("keydown", listener, true);
    return () => document.removeEventListener("keydown", listener, true);
  }, []);

  // Pressed with the mouse a button in the words or the bar gives the focus
  // back to the words, so that Space and Page Down read on and never press it
  // a second time. Pressed with a key it keeps it.
  const onClick = (event) => {
    const button = event.target.closest?.("button");
    if (!button || event.detail === 0 || !root.current.contains(button)) return;
    if (button.closest(".ann, .search, .tabs2, .turns, .rail, .bar .fline")) {
      return;
    }
    if (button.getAttribute("aria-haspopup")) return;
    if (document.activeElement !== button) return;
    const turn = button.closest(".turn");
    if (turn) turn.focus({ preventScroll: true });
    else body.current?.focusWords();
  };

  // ---- Where each of them leads ----
  const details = detailsOf(facts, {
    unit,
    id: sessionId ?? "",
    userLink: facts?.userId
      ? userPageLink(facts.userId, { time: facts.startedAt })
      : undefined,
    more: topic?.name
      ? [
          {
            label: "Topic",
            value: topic.name,
            to: topic.href,
            toName: "Open the topic",
          },
        ]
      : [],
  });
  const address =
    projectId && sessionId && unit === "session"
      ? paths.dashboard.observeSession(projectId, sessionId)
      : null;
  const hasWords = exchanges.length > 0;
  const menu = [
    wide
      ? []
      : [
          ...screenActions,
          hasWords && { id: "find", text: "Search messages", onClick: find },
          total > 1 && {
            id: "timeline",
            text: "Timeline",
            on: timeline,
            onClick: () => setTimeline(!timeline),
          },
          {
            id: "link",
            text: "Copy link",
            onClick: () => linkTo(null),
          },
        ],
    [
      hasWords && {
        id: "raw",
        text: "Raw text",
        on: raw,
        onClick: () => setRaw(!raw),
      },
      fullWidth && {
        id: "width",
        text: "Full width",
        on: fullWidth.on,
        onClick: fullWidth.toggle,
      },
    ],
    [
      hasWords && {
        id: "copy",
        text: "Copy conversation",
        onClick: () =>
          copy(
            asPlainText(exchanges),
            exchanges.length < total
              ? `The ${exchanges.length} loaded turns copied`
              : "Conversation copied",
          ),
      },
      {
        id: "id",
        text: `Copy ${unit} ID`,
        onClick: () => copy(sessionId, `${cap(unit)} ID copied`),
      },
      unit === "session" && {
        id: "share",
        text: "Share...",
        onClick: () => setSharing(true),
      },
      address &&
        width !== "page" && {
          id: "tab",
          text: "Open in new tab",
          href: address,
        },
    ],
    more,
    wide
      ? [
          {
            id: "keys",
            text: "Keyboard shortcuts",
            key: "?",
            onClick: () => setKeysAnchor(moreRef.current),
          },
        ]
      : [],
  ];
  const nth = walk && walk.index !== null && walk.index >= 0;
  const which = walk?.which ? ` ${walk.which}` : "";
  const missing = status === "missing";
  const workspace = currentWorkspaceDisplayName || "the workspace";

  return (
    <Box
      ref={root}
      className="reader"
      data-testid="session-screen"
      data-session-id={sessionId}
      data-wide={wide ? "" : undefined}
      data-slim={wideness < SLIM ? "" : undefined}
      data-tight={wideness < TIGHT ? "" : undefined}
      data-form={showsForm ? "" : undefined}
      tabIndex={-1}
      sx={[readerSx, screenSx]}
      onClick={onClick}
      onKeyDown={onKeyInside}
    >
      {children}
      <SessionBar
        unit={unit}
        sessionId={sessionId ?? ""}
        projectId={projectId}
        facts={facts}
        details={details}
        coverage={words.coverage}
        drawn={drawn}
        gone={missing}
        walk={
          near && {
            ...near,
            place: nth
              ? `${walk.index + 1} of ${walk.total}${which}`
              : undefined,
            spoken: nth
              ? `${cap(unit)} ${walk.index + 1} of ${walk.total}${which}`
              : undefined,
            names: {
              prev: walk?.nameAt?.(-1) ?? "",
              next: walk?.nameAt?.(1) ?? "",
            },
          }
        }
        onStep={step}
        onCopyLink={() => {
          // The turn one is on, when it is not the one it begins with.
          const reading = body.current?.reading() ?? 0;
          linkTo(reading > 0 ? reading : null);
        }}
        menu={menu}
        moreRef={moreRef}
        keysAnchor={keysAnchor}
        onKeys={setKeysAnchor}
        shareOpen={sharing}
        onShare={setSharing}
        onClose={onClose}
      />
      {missing ? (
        <div className="sheet nothing">
          <div className="main">
            <div className="talk" tabIndex={-1}>
              <NoWords
                title={`${cap(unit)} not found`}
                role="alert"
                data-testid="session-missing"
                action={
                  projectId && (
                    <Button
                      variant="outlined"
                      color="inherit"
                      size="medium"
                      component={RouterLink}
                      to={paths.dashboard.observeSessions(projectId)}
                    >
                      Open Sessions
                    </Button>
                  )
                }
              >
                {`It isn't in ${workspace}, the one that is open, or it was deleted. If somebody sent you this link, switch to their workspace.`}
              </NoWords>
            </div>
          </div>
        </div>
      ) : (
        isThere && (
          <SessionBody
            key={heldKey}
            ref={body}
            root={root}
            words={words}
            unit={unit}
            sessionId={sessionId ?? ""}
            projectId={projectId}
            wide={wide}
            held={kept.current.get(heldKey)}
            at={isFirst ? at : null}
            tab={tab}
            onTab={setTab}
            raw={raw}
            onRaw={() => setRaw(!raw)}
            finding={finding}
            onFinding={(on) => (on ? setFinding(true) : closeFind())}
            query={query}
            onQuery={setQuery}
            form={
              showsForm ? (
                <AnnotationForm
                  sessionId={sessionId}
                  unit={unit}
                  labels={labels}
                  answers={answers}
                  // Until it is known there may be one: a press waits for it.
                  hasNext={Boolean(near?.nextId || near?.waiting)}
                  onNext={() => step(1)}
                  onClose={() => label(false)}
                  onAddLabel={() => setAdding(true)}
                />
              ) : null
            }
            given={answers.given}
            facts={facts}
            details={details}
            actions={screenActions}
            evalCount={evalCount}
            newTask={
              canEdit && projectId
                ? `${paths.dashboard.tasks}/create?project=${projectId}`
                : undefined
            }
            timeline={timeline}
            onTrace={openTrace}
            onCopyTurn={linkTo}
            say={say}
          />
        )
      )}
      <Popover
        open={noLabels && !adding}
        anchorEl={() =>
          root.current?.querySelector("[data-action='annotate']") ??
          moreRef.current
        }
        onClose={closeNoLabels}
        // Over the button at the foot of the column, or under the menu.
        anchorOrigin={{
          vertical: wide ? "top" : "bottom",
          horizontal: wide ? "left" : "right",
        }}
        transformOrigin={{
          vertical: wide ? "bottom" : "top",
          horizontal: wide ? "left" : "right",
        }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-label": "Annotations",
            sx: {
              mt: wide ? "-8px" : "4px",
              width: 336,
              maxWidth: "calc(100vw - 32px)",
              display: "grid",
              justifyItems: "start",
              gap: "12px",
              p: "14px 16px 16px",
              typography: "reading_side",
            },
          },
        }}
      >
        <Box component="p" sx={{ m: 0, color: "text.secondary" }}>
          This project has no labels yet. A label is a question you answer for
          each session, such as a rating or yes or no.
        </Box>
        <Button
          variant="outlined"
          color="inherit"
          size="medium"
          startIcon={<Iconify icon="solar:add-linear" width={14} />}
          onClick={() => setAdding(true)}
        >
          Add label
        </Button>
      </Popover>
      {canAnswer && (
        <AddLabelDrawer
          open={adding}
          onClose={() => setAdding(false)}
          projectId={projectId}
          onLabelsChanged={answers.askAgain}
        />
      )}
      {dataset?.open && (
        <Suspense fallback={null}>
          <AddDataset
            actionToDataset
            overlay
            handleClose={() => setDataset(null)}
            onSuccess={() => setDataset(null)}
            selectedTraces={dataset.traces}
            about={
              dataset.of > dataset.traces.length
                ? `Adds ${dataset.traces.length} of the ${dataset.of} traces of this session.`
                : `Adds the ${count(dataset.traces.length, "trace")} of this session.`
            }
          />
        </Suspense>
      )}
      {trace && (
        <TraceDetailDrawerV2
          traceId={trace.traceId}
          open={trace.open}
          onClose={() => setTrace((was) => was && { ...was, open: false })}
          projectId={projectId || traceDetail?.trace?.project || undefined}
          hasPrev={false}
          hasNext={false}
        />
      )}
      <div className="sr" aria-live="polite">
        {live}
      </div>
    </Box>
  );
});
SessionScreen.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  projectId: PropTypes.string,
  unit: PropTypes.oneOf(["session", "run", "call"]),
  // `opened`: another number for every click, so that the same row opens
  // again after one went on from it.
  rowData: PropTypes.object,
  facts: PropTypes.object,
  at: PropTypes.shape({
    traceId: PropTypes.string,
    turn: PropTypes.number,
  }),
  topic: PropTypes.shape({ name: PropTypes.string, href: PropTypes.string }),
  navigationContext: PropTypes.object,
  walk: PropTypes.object,
  // Told which session is shown, also after Prev and Next.
  onShow: PropTypes.func,
  userIdForUserMode: PropTypes.string,
  actions: PropTypes.array,
  more: PropTypes.array,
  copyLink: PropTypes.func,
  width: PropTypes.oneOf(["wide", "narrow", "page"]),
  fullWidth: PropTypes.object,
  memory: PropTypes.object,
  // What the drawer puts at its edge.
  children: PropTypes.node,
};

export default SessionScreen;
