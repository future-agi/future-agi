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
import { focusManager } from "@tanstack/react-query";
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
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useIsKnownRead } from "src/sections/topics/explore/observe/observeTopicColumn";
import { copyToClipboard } from "src/utils/utils";
import { userPageLink } from "../Insights/insightsLinks";
import { readerSx } from "./reader/readerStyles";
import { light } from "./reader/useReaderPlace";
import { grouped } from "./reader/readerText";
import { cap } from "./reader/words";
import { isSecondClick } from "./doubleClick";
import { AnnotationForm } from "./SessionAnnotations";
import SessionBar from "./SessionBar";
import SessionBody from "./SessionBody";
import { NoWords } from "./SessionConversation";
import { useSessionEvals } from "./SessionEvalsList";
import { useScreenChoices } from "./screenChoices";
import { screenSx } from "./screenStyles";
import {
  asPlainText,
  awayWords,
  count,
  detailsOf,
  factsOfRow,
} from "./screenWords";
import useAnswers from "./useAnswers";
import useBackStep, { useStepLeft } from "./useBackStep";
import useSessionReading, {
  readingOfRow,
  useReadingAhead,
} from "./useSessionReading";
import useSessionWords, { useDrawn } from "./useSessionWords";
import { useTraceDrawerStore } from "./useTraceDrawerStore";
import useUnitWords from "./useUnitWords";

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

// Parts one stays in after a button of theirs was pressed: also the reading,
// for whoever judges one after the other.
const KEEPS_FOCUS =
  ".ann, .search, .tabs2, .turns, .rail, .bar .fline, .bar .nth, .claimed, .stuck, .list, .notice";
// Where Escape leads from a field: to the label it answers, or to what the
// opener's notice is about.
const FIELD_OF = "[data-field], .notice [tabindex='-1']";

const NO_ACTIONS = [];
// Opened counts what was in sight for so long, not what one ran past.
const SEEN_MS = 1000;
// So long after its words what stands around them waits for the next one's.
const REST_MS = 1000;
// One that is gone to with Prev or Next has to stay for so long before its
// evals and answers are read. Asked for with every step they fill the server,
// and it is the next one's words that wait for them.
const SETTLE_MS = 400;

const SessionScreen = React.forwardRef(function SessionScreen(
  {
    open = true,
    onClose,
    projectId: projectIdProp,
    unit = "session",
    rowData,
    facts: ofRow = null,
    at = null,
    topic = null,
    known = null,
    labels: outcomeLabels,
    awaitsReading = false,
    removal = null,
    navigationContext,
    walk = null,
    notice = null,
    onShow,
    onSeen,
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
  // A run or a call is no session to query: its words and its reading come in
  // one answer.
  const isSession = unit === "session";
  const ofSession = useSessionWords({
    sessionId: isSession ? sessionId : null,
    navigationContext,
    // The opener knows what stands beside it: the server is not asked.
    besideKnown: Boolean(walk),
    userId: userIdForUserMode,
    open,
  });
  const ofUnit = useUnitWords(isSession ? null : sessionId ?? null, {
    projectId,
    lens: topic?.lens,
    userId: known?.user_id,
    enabled: open,
  });
  const words = isSession ? ofSession : ofUnit.words;
  const { exchanges } = words;
  const { readAhead } = ofSession;
  const unitDrawn = useDrawn(
    !isSession && words.status === "ready" ? sessionId : null,
  );
  const drawn = isSession ? ofSession.drawn : unitDrawn;

  // The page behind marks the row of the one that is shown.
  useEffect(() => {
    if (open) onShow?.(sessionId);
  }, [open, onShow, sessionId]);

  // ---- The AI's reading ----
  // Asked for once the words are drawn, and only where this person may see
  // Topics of the project. Opened from its topic it is known to be read, and
  // is asked for beside the words.
  const fromTopic = Boolean(known || topic?.id);
  // Who does not want it in Observe switches it off, and none is asked for.
  // That is never applied to an opening from a topic or the map.
  const { reading: choosesReading, setReading: chooseReading } =
    useScreenChoices();
  const isInsights = fromTopic || width === "narrow" || !isSession;
  const wantsReading = isInsights || choosesReading;
  // The list it was opened from may know as much as a topic or the map does.
  const isListed = useIsKnownRead(projectId, isSession ? sessionId : null);
  const awaits = wantsReading && (awaitsReading || isListed);
  const alone = useSessionReading({
    wanted: wantsReading,
    projectId,
    id: open && isSession ? sessionId : null,
    lens: topic?.lens,
    after: drawn,
    known,
    topic: fromTopic ? topic : null,
    awaits,
  });
  // Of a run or a call its row says it until the one answer is there.
  const ofRowRead = useMemo(
    () =>
      !isSession && known && String(known.unit_id) === String(sessionId)
        ? readingOfRow(known, topic, topic?.lens)
        : null,
    // The topic is a new object with every drawing of the opener.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [isSession, known, sessionId, topic?.id, topic?.name, topic?.lens],
  );
  const session = isSession
    ? alone
    : {
        ...ofUnit.reading,
        // Its answer counts also where it says that there is none any more.
        reading:
          words.status === "ready" || words.status === "missing"
            ? ofUnit.reading.reading
            : ofRowRead,
      };
  const canJudge = useCanStartRuns();
  // A session whose text was deleted is not found any more, and what was read
  // of it still is.
  const isRead = Boolean(session.reading);
  const missing =
    words.status === "missing" && !isRead && !(fromTopic && session.waiting);
  const status =
    words.status === "missing" && !missing
      ? (isRead && "ready") || "waiting"
      : words.status;

  // ---- The words on their way ----
  // What the opener's row knows stands from the first paint.
  const isFirst = sessionId === rowData?.session_id;
  const facts =
    words.facts ?? (isFirst ? ofRow ?? factsOfRow(known, unit) : null);

  // ---- Prev and Next ----
  const { neighbours } = words;
  const near = useMemo(() => {
    if (walk) {
      return {
        prevId: walk.prevId,
        nextId: walk.nextId,
        waiting: walk.index === null || Boolean(walk.waiting),
        failed: Boolean(walk.failed),
      };
    }
    return neighbours.state === "none"
      ? null
      : {
          prevId: neighbours.prevId,
          nextId: neighbours.nextId,
          waiting: neighbours.state === "waiting",
          failed: neighbours.state === "failed",
        };
    // The object is another one in every drawing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [walk, neighbours.state, neighbours.prevId, neighbours.nextId]);
  // Whether the words take the focus once they are there.
  const takesFocus = useRef(false);
  const walked = useRef(false);
  // The one gone to from in here: the drawer is told its id by the opener, and
  // does not take that for another one opened from the page behind.
  const own = useRef(null);
  // The one gone to with J or K from another one's reading: whoever judges one
  // after the other stays there, on the same two buttons (SessionBody).
  const judges = useRef(null);
  const goTo = (id, stay) => {
    judges.current = null;
    walked.current = true;
    own.current = walk ? id : null;
    takesFocus.current = !stay;
    // Until its words are there the screen itself holds it, so that a key
    // pressed meanwhile is not the page's.
    if (!stay) root.current?.focus({ preventScroll: true });
    setTrace(null);
    if (walk) walk.onOpen(id);
    else setMoved({ opening, id });
  };
  // The list behind "6 of 58". While it is open J, K, Prev and Next move in it,
  // and with two columns the words beside it follow: that is looking, and does
  // not count as opened until one rests on it.
  const { List } = walk ?? {};
  const [listOpen, setListOpen] = useState(false);
  const listMove = useRef(null);
  const registerMove = useCallback((move) => {
    listMove.current = move;
  }, []);
  const cameFrom = useRef(null);
  const passing = useRef(false);
  const openList = () => {
    cameFrom.current = { id: sessionId, which: walk?.which };
    setListOpen(true);
  };
  const closeList = ({ back = false, undo = false } = {}) => {
    setListOpen(false);
    passing.current = false;
    // Looking is undone. Whoever chose another part of the list meanwhile
    // reads on in that one, at the conversation that is on the screen.
    const { id, which } = cameFrom.current;
    if (undo && which === walk?.which && id !== sessionId) goTo(id, true);
    if (back) root.current?.querySelector("[data-list]")?.focus();
  };
  // What stood in sight for a second counts as opened.
  const seen = useRef(onSeen);
  seen.current = onSeen;
  useEffect(() => {
    if (!open || !drawn || passing.current) return undefined;
    const timer = setTimeout(() => seen.current?.(sessionId), SEEN_MS);
    return () => clearTimeout(timer);
  }, [open, drawn, sessionId, listOpen]);

  // A step asked for before the neighbours are known is taken once they are.
  const wanted = useRef(null);
  const step = (way, stay = false) => {
    if (listOpen && listMove.current) {
      listMove.current(way);
      return;
    }
    const id = way > 0 ? near?.nextId : near?.prevId;
    if (id) goTo(id, stay);
    else if (near?.waiting || near?.failed) {
      wanted.current = { way, stay, sessionId };
      // They could not be read: a press asks for them again.
      if (walk) walk.readOn?.();
      else if (near.failed) neighbours.again?.();
    }
  };
  // The opener's list may end near this one. It reads on beside the words of a
  // session that was just opened there, for a page of a list takes longer than
  // they do; for one that is gone to, once its words are there.
  const readOn = walk?.readOn;
  const press = open ? rowData?.opened ?? 0 : null;
  const pressed = useRef(null);
  useEffect(() => {
    const isOpening = pressed.current !== press;
    pressed.current = press;
    if (open && (drawn || isOpening)) readOn?.();
  }, [open, press, drawn, sessionId, readOn]);
  useEffect(() => {
    const want = wanted.current;
    if (!want || near?.waiting) return;
    wanted.current = null;
    if (want.sessionId !== sessionId) return;
    if (near?.failed) {
      const failed = `Couldn't load the ${want.way > 0 ? "next" : "previous"} session. Try again.`;
      enqueueSnackbar(failed, { variant: "error" });
      say(failed);
    } else step(want.way, want.stay);
    // Only when the neighbours come in.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [near]);
  // The next one is read ahead: where the opener has the list, and for
  // whoever has gone to another one already. A run or a call is no session to
  // query: its opener reads the next one.
  // What stands around the words is not asked for when somebody only goes by.
  // It waits until the next one's words are here, or there are none to read;
  // but never longer than a moment, whatever the way to the next one does.
  const nextId = isSession && !walk?.nextIsOther ? near?.nextId : null;
  const isNextUnknown = isSession && Boolean(near?.waiting);
  // Who opens one means to read it: only after a step it has to settle.
  const [settledAt, setSettledAt] = useState(null);
  const isSettled = drawn && (!walked.current || settledAt === sessionId);
  useEffect(() => {
    if (!drawn) return undefined;
    const timer = setTimeout(() => setSettledAt(sessionId), SETTLE_MS);
    return () => {
      clearTimeout(timer);
      setSettledAt(null);
    };
  }, [drawn, sessionId]);
  const [restsAt, setRestsAt] = useState(null);
  const isResting = isSettled && restsAt === sessionId;
  useEffect(() => {
    if (!drawn) return undefined;
    const timer = setTimeout(() => setRestsAt(sessionId), REST_MS);
    return () => {
      clearTimeout(timer);
      setRestsAt(null);
    };
  }, [drawn, sessionId]);
  useEffect(() => {
    if (!drawn || isNextUnknown) return undefined;
    if (!nextId || !(walk || walked.current)) {
      setRestsAt(sessionId);
      return undefined;
    }
    let isHere = true;
    readAhead(nextId).then(() => {
      if (isHere) setRestsAt(sessionId);
    });
    return () => {
      isHere = false;
    };
  }, [drawn, isNextUnknown, nextId, walk, readAhead, sessionId]);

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

  // The next one's reading is read ahead like its words, once this one's is
  // here.
  useReadingAhead({
    projectId,
    id: nextId,
    lens: topic?.lens,
    enabled:
      wantsReading &&
      drawn &&
      alone.may &&
      !alone.waiting &&
      Boolean(walk || walked.current),
  });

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
    // Without its words a session can be answered all the same.
    ready: drawn || words.status === "failed",
    resting: isResting,
    wanted: labelling,
  });
  const { labels } = answers;
  // When the form was last asked for with a press. The form itself is made
  // anew in every session.
  const openedAt = useRef(0);
  const label = (on) => {
    if (on) openedAt.current = Date.now();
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

  // ---- Evals ----
  // The words say how many the session has. The results themselves are read
  // at once for whoever comes near their tab, and for the AI's reading, which
  // names them, as soon as the session has settled. Where the server does not
  // say how many there are they are read for their number; where it could not
  // count them it is not asked again.
  const [evalsNear, setEvalsNear] = useState(null);
  useEffect(() => {
    if (tab === "evals") setEvalsNear(sessionId);
  }, [tab, sessionId]);
  // Whoever comes back to the window sees what is new: the words are not read
  // again then, so their number would stay as it was.
  useEffect(() => {
    if (!open || !drawn || !isSession) return undefined;
    return focusManager.subscribe(() => {
      if (focusManager.isFocused()) setEvalsNear(sessionId);
    });
  }, [open, drawn, isSession, sessionId]);
  const said = ofSession.evalTotal;
  const asksEvals =
    evalsNear === sessionId ||
    (said > 0 && isRead && isSettled) ||
    (said === undefined && isResting);
  const { data: evalPages } = useSessionEvals(sessionId, {
    enabled: isSession && drawn && asksEvals,
  });
  // Until they are here the reading does not say how the evals ended.
  const evalsUnread = isSession && said !== 0 && !evalPages;
  const evalTotal = (asksEvals ? evalPages?.pages[0]?.total : null) ?? said;
  const evalCount =
    (evalTotal ?? 0) +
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
  const closeTrace = () => setTrace((was) => was && { ...was, open: false });
  // Back closes the trace, and the session stays at the turn one was at.
  useBackStep("openTrace", Boolean(trace?.open), closeTrace);
  useStepLeft("openTrace");

  // ---- Links ----
  const linkTo = (index) => {
    const turn =
      index === null
        ? null
        : exchanges.find((one) => one.index === index) ?? null;
    // Below the first page its number finds the turn without reading all that
    // stands before it.
    const number = turn && turn.index >= 10 ? turn.index + 1 : null;
    if (copyLink) copyLink(turn?.traceId ?? null, number);
    else {
      const address = paths.dashboard.observeSession(projectId, sessionId, {
        traceId: turn?.traceId,
        turn: number,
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
            // The button stands there until the project's labels are known. From
            // the menu there is no event.
            onClick: (event) => {
              if (labelling && isSecondClick(event, openedAt)) return;
              label(!labelling);
            },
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
    const isOwn = own.current !== null && own.current === sessionId;
    own.current = null;
    if (isOwn) return;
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
      `${walk && walk.index !== null && walk.index >= 0 ? `${walk.index + 1} of ${walk.total}${walk.isAtLeast ? "+" : ""}: ` : ""}${cap(unit)}, ${count(total, "turn")}`,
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
    // To read on, as after every other button of the bar: in one column search
    // is in the menu, and has no button to go back to.
    body.current?.focusWords();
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
      // One step at a time, the last thing that was opened first.
      if (listOpen) closeList({ back: true, undo: true });
      else if (!typing(target) && body.current?.escape()) {
        take();
        return;
      } else if (tab === "words" && finding) closeFind();
      else if (typing(target)) target.closest(FIELD_OF)?.focus();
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
        // Also while the one before is still on its way there.
        const inReading =
          Boolean(target.closest?.(".claimed, .stuck")) ||
          (target === box && judges.current === sessionId);
        const next = way > 0 ? near.nextId : near.prevId;
        step(way, inReading);
        if (inReading && next && !listOpen) {
          judges.current = next;
          // Until the next one's reading is there no key is the page's.
          box.focus({ preventScroll: true });
        }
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
    if (button.closest(KEEPS_FOCUS)) return;
    if (button.getAttribute("aria-haspopup")) return;
    if (document.activeElement !== button) return;
    const turn = button.closest(".turn");
    if (turn) turn.focus({ preventScroll: true });
    else body.current?.focusWords();
  };
  // A letter and the words it stands for light up together.
  const lit = useRef(null);
  const onPoint = (event) => {
    const item = event.target.closest?.("[data-v]");
    const letter = item ? item.dataset.v : null;
    if (letter === lit.current) return;
    lit.current = letter;
    light(root.current, letter);
  };

  // ---- Where each of them leads ----
  // The ID its list shows, which is the one the customer's app sent.
  const name = facts?.name ?? (isFirst ? ofRow?.name : undefined);
  const details = detailsOf(facts, {
    unit,
    id: sessionId ?? "",
    name,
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
          // A run or a call is one trace, which has none.
          isSession &&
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
      // Only where there is one, or it was switched off.
      !isInsights &&
        (session.reading || (!wantsReading && alone.may)) && {
          id: "reading",
          text: "AI reading",
          on: wantsReading,
          onClick: () => {
            const change = () => chooseReading(!wantsReading);
            if (body.current) body.current.keep(change);
            else change();
          },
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
        onClick: () => copy(name || sessionId, `${cap(unit)} ID copied`),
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
  // "6 of 58", or why it has no place in the list it was opened from.
  const which = walk?.which ? ` ${walk.which}` : "";
  let nth = "";
  if (walk && walk.index !== null) {
    nth =
      walk.index < 0
        ? awayWords(walk.away)
        : `${grouped(walk.index + 1)} of ${grouped(walk.total)}${walk.isAtLeast ? "+" : ""}${which}`;
  }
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
      onMouseOver={onPoint}
      onFocus={onPoint}
    >
      {children}
      <SessionBar
        unit={unit}
        sessionId={sessionId ?? ""}
        projectId={projectId}
        facts={facts}
        details={details}
        coverage={words.coverage}
        resting={isResting}
        gone={missing}
        walk={
          near && {
            ...near,
            place: nth || undefined,
            spoken:
              walk && walk.index !== null && walk.index >= 0
                ? `${cap(unit)} ${nth}`
                : nth || undefined,
            listOf: topic?.name,
            listOpen,
            onList: List
              ? () => (listOpen ? closeList({ back: true }) : openList())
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
        judges={canJudge && Boolean(session.reading)}
        onKeys={setKeysAnchor}
        shareOpen={sharing}
        onShare={setSharing}
        onClose={onClose}
      />
      {notice && <div className="notice">{notice}</div>}
      {missing ? (
        <div className="sheet nothing">
          <div className="main">
            <div className="talk" tabIndex={-1}>
              <NoWords
                title={`${cap(unit)} not found`}
                role="alert"
                data-testid="session-missing"
                action={
                  projectId &&
                  isSession && (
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
            words={status === words.status ? words : { ...words, status }}
            session={session}
            fromTopic={fromTopic}
            awaitsReading={awaits}
            drawn={drawn}
            // The opener's words are short ones, made for a legend. A session
            // is opened from many places, and says the same in all of them.
            labels={isSession ? undefined : outcomeLabels}
            can={canJudge}
            judges={judges}
            removal={removal}
            onOpenTrace={(traceId) => setTrace({ traceId, open: true })}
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
              showsForm
                ? (about) => (
                    <AnnotationForm
                      sessionId={sessionId}
                      unit={unit}
                      labels={labels}
                      answers={answers}
                      // Until it is known there may be one: a press waits.
                      hasNext={Boolean(
                        near?.nextId || near?.waiting || near?.failed,
                      )}
                      openedAt={openedAt}
                      onNext={() => step(1)}
                      onClose={() => label(false)}
                      onAddLabel={() => setAdding(true)}
                    >
                      {about}
                    </AnnotationForm>
                  )
                : null
            }
            given={answers.given}
            facts={facts}
            details={details}
            actions={screenActions}
            evalCount={evalCount}
            evalsUnread={evalsUnread}
            onEvalsNear={() => setEvalsNear(sessionId)}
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
      {listOpen && List && (
        <List
          wide={wide}
          onPick={(id) => {
            closeList();
            if (id !== sessionId) goTo(id);
            else body.current?.focusWords();
          }}
          onShow={(id) => {
            passing.current = true;
            goTo(id, true);
          }}
          onClose={closeList}
          register={registerMove}
        />
      )}
      <Popover
        open={noLabels && !adding}
        anchorEl={() =>
          root.current?.querySelector("[data-action='annotate']") ??
          moreRef.current
        }
        // What it lies on covers the button, and takes its second click.
        onClose={(event) => {
          if (!isSecondClick(event, openedAt)) closeNoLabels();
        }}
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
          takesFocus
          focusBack={() =>
            root.current?.querySelector(
              `[data-trace-id="${trace.traceId}"] .open1`,
            ) ?? root.current
          }
          onClose={closeTrace}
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
  topic: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    href: PropTypes.string,
    lens: PropTypes.string,
  }),
  // Its row in the topic's list.
  known: PropTypes.object,
  // The project's words for the outcomes.
  labels: PropTypes.object,
  // The opener knows that it was read: the reading's place is held.
  awaitsReading: PropTypes.bool,
  // Remove from topic, where the opener does it itself.
  removal: PropTypes.object,
  navigationContext: PropTypes.object,
  walk: PropTypes.object,
  // Why it is open, under the bar.
  notice: PropTypes.node,
  // Told which session is shown, also after Prev and Next.
  onShow: PropTypes.func,
  // Told which one stood in sight long enough to count as opened.
  onSeen: PropTypes.func,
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
