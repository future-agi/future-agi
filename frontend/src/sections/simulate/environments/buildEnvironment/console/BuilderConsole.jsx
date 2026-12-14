import PropTypes from "prop-types";
import {
  Fragment,
  useCallback,
  useEffect,
  useImperativeHandle,
  useReducer,
  useRef,
  useState,
} from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  IconButton,
  Checkbox,
  FormControlLabel,
  Tooltip,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { visuallyHidden } from "@mui/utils";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";

import { ENV_TAB_RAIL_HEIGHT } from "../../environmentOptions";
import { POST_BUILD_CHECK_LINE } from "src/api/simulate-environments/conversationProjection";
import { CONSOLE_COPY, LIST_PADDING } from "../build.constants";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import ViewerLock from "../../components/ViewerLock";
import { WORKSPACE_COPY } from "../../workspace/workspace.constants";
import KeepPlace from "./KeepPlace";
import OlderChat, { GapLine, WithoutSteps } from "./OlderChat";
import SearchStatus from "./SearchStatus";
import useOpenAtMessage from "./useOpenAtMessage";
import useReaderScroll from "./useReaderScroll";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import { JumpToLatestBar, StopOrbit } from "./BuilderProgress";
import { Turn } from "./ConsoleTurn";
// Voice input is temporarily disabled (Web Speech is blocked in Brave); re-enable
// with a server-side transcription path. Kept for that follow-up.
// import VoiceInput from "./VoiceInput";
import { subscribeComposerScaffold } from "./composerScaffoldBus";
import { POLICY_LABEL } from "../../workspace/sources/sources.constants";
import AddSourceMenu from "../../workspace/sources/AddSourceMenu";
import KnowledgeBasePicker from "../../workspace/sources/KnowledgeBasePicker";
import { knowledgeSelectionOf } from "../../buildDrawer/forms/shared/useBuildSources";

const INITIAL = {
  draft: "",
  scaffolds: [],
  files: [],
  policyFiles: [],
  knowledge: [],
};

// Not the build forms' by-name merge: a message can carry two files that share a name.
const sameFile = (a, b) => a.name === b.name && a.size === b.size;

function composerReducer(state, action) {
  switch (action.type) {
    case "draft":
      return { ...state, draft: action.value };
    case "scaffold":
      return state.scaffolds.includes(action.text)
        ? state
        : { ...state, scaffolds: [...state.scaffolds, action.text] };
    case "unscaffold":
      return {
        ...state,
        scaffolds: state.scaffolds.filter((_, i) => i !== action.index),
      };
    // The same file picked twice is attached once.
    case "attach":
      return {
        ...state,
        files: [
          ...state.files,
          ...action.files.filter(
            (file, i) =>
              !state.files.some((one) => sameFile(one, file)) &&
              action.files.findIndex((one) => sameFile(one, file)) === i,
          ),
        ],
      };
    case "policy":
      return {
        ...state,
        policyFiles: action.checked
          ? [...state.policyFiles, action.file]
          : state.policyFiles.filter((f) => f !== action.file),
      };
    case "unattach":
      return {
        ...state,
        files: state.files.filter((_, i) => i !== action.index),
        policyFiles: state.policyFiles.filter(
          (f) => f !== state.files[action.index],
        ),
      };
    // One chip per Knowledge base: picking it again replaces the pick.
    case "attachKnowledge":
      return {
        ...state,
        knowledge: [
          ...state.knowledge.filter(
            (one) => one.selection.kb_id !== action.item.selection.kb_id,
          ),
          action.item,
        ],
      };
    case "unattachKnowledge":
      return {
        ...state,
        knowledge: state.knowledge.filter((_, i) => i !== action.index),
      };
    case "clear":
      return INITIAL;
    default:
      return state;
  }
}

// Tight on purpose: rows are about 34px, so anything wider pulls back someone
// reading the last few rows.
const NEAR_BOTTOM_PX = 8;

// Things worth reading. Tool rows and other progress only keep the ship flying,
// or the new-message ping would replace it almost at once. Rebuild and rollback
// cards are their own system turns, with no steps; how a fix ended is a card.
const MESSAGE_KINDS = new Set(["note", "ask", "error"]);

const countMessages = (turns) =>
  (turns || []).reduce(
    (total, turn) =>
      total +
      (turn.role === "system" || turn.card ? 1 : 0) +
      (turn.steps || []).filter((s) => MESSAGE_KINDS.has(s.kind)).length,
    0,
  );

/**
 * The console, as a chat.
 *
 * Read like a conversation rather than a log: a measured column, the user's own
 * turns in a bubble and the builder's in plain text, tool calls folded into
 * quiet rows. Steps stream in one at a time so you can watch the work and
 * interrupt it.
 *
 * `preComposer` is kept for parity with the designer (an intake questionnaire
 * or a selection-context chip pins there).
 *
 * `frozen` holds submission until the environment is Live or approved: editors
 * can still type a draft, and pressing Enter or clicking Send explains why in an
 * inline note without submitting. `unavailable` is for chats that will never
 * reconnect (for example, a run with no saved workspace) and keeps the composer
 * disabled.
 *
 * `canAttach` adds a paperclip: picked files show as chips above the input
 * and go with the message as `onSend(text, files)`. `attachHold` shows the
 * paperclip disabled, with the hold as its tooltip. With `sourceMenu` the
 * paperclip opens the Sources Add source menu instead, and Knowledge base
 * picks go with the message too: `onSend(text, files, policyFiles, knowledge)`.
 *
 * `onCollapse` adds a collapse button to the header. `active` is false while
 * the console is collapsed (mounted but hidden); it skips the auto-scroll then
 * and jumps to the latest turn once the console is shown again.
 *
 * Scrolling up stops the list following new events, so the user keeps their
 * place; a bar above the composer shows work continuing or a new message.
 */
export default function BuilderConsole({
  turns,
  running,
  onSend,
  onStop,
  canStop = false,
  working = canStop,
  stopping = false,
  preComposer,
  emptyMessage,
  frozen = false,
  frozenReason,
  unavailable = false,
  initialDraft = "",
  onDraftChange,
  answerWithOptions = false,
  canAttach = false,
  attachHold,
  canChooseFilePurpose = false,
  sourceMenu,
  onCollapse,
  collapseRef,
  scrollRef,
  active = true,
}) {
  const [state, dispatch] = useReducer(
    composerReducer,
    initialDraft,
    (draftValue) => ({ ...INITIAL, draft: draftValue || "" }),
  );
  const { canEdit } = useSimulationAccess();
  const { draft, scaffolds, files, knowledge } = state;
  const fileRef = useRef(null);
  const [menuAnchor, setMenuAnchor] = useState(null);
  const [kbOpen, setKbOpen] = useState(false);
  // Lets the owner reopen the Knowledge base picker, after a file it can't read.
  useEffect(() => {
    if (!sourceMenu?.openRef) return undefined;
    const ref = sourceMenu.openRef;
    ref.current = () => setKbOpen(true);
    return () => {
      ref.current = null;
    };
  }, [sourceMenu?.openRef]);
  const theme = useTheme();
  const listRef = useRef(null);
  // Where the held messages and steps start.
  const starts = (turns || []).filter((turn) => turn.role === "history");
  // Messages and steps load one at a time, the one that starts lower first, so
  // neither shows for long without the other it belongs with.
  const loadsFirst = (turn) =>
    starts
      .slice(starts.indexOf(turn) + 1)
      .every((lower) => !lower.hasOlder || lower.failed);
  const autoLoads = (turn) => {
    if (turn.id === "gap") return reader.movedDown;
    if (turn.afterGap && reader.movedDown) return false;
    return reader.movedUp && (turn.id === "older-around" || loadsFirst(turn));
  };
  const lastScrollRef = useRef({ top: 0, height: 0 });
  const [following, setFollowing] = useState(true);
  const messageCount = countMessages(turns);
  const [seenMessages, setSeenMessages] = useState(messageCount);

  useEffect(
    () =>
      subscribeComposerScaffold((text) => dispatch({ type: "scaffold", text })),
    [],
  );
  // Reading by hand ends a search for a message.
  const reader = useReaderScroll(listRef, () => search.stop());
  const search = useOpenAtMessage({
    active,
    listRef,
    count: turns?.length ?? 0,
    older: starts.find((turn) => turn.id === "older-messages"),
    onFound: (target) => {
      setFollowing(false);
      scrollToNode(target);
    },
    onLatest: () => {
      setFollowing(true);
      scrollToLatest();
    },
  });
  const { startOwnScroll } = reader;
  const reduceMotion = usePrefersReducedMotion();
  // Where a `show` is scrolling the list, until it gets there.
  const shownTop = useRef(null);
  // Puts a message's top at the top of the list; returns where the list goes.
  const scrollToNode = useCallback(
    (target) => {
      const list = listRef.current;
      const top = target.offsetTop - list.offsetTop;
      startOwnScroll();
      list.scrollTo?.({ top, behavior: reduceMotion ? "auto" : "smooth" });
      return Math.max(0, Math.min(top, list.scrollHeight - list.clientHeight));
    },
    [startOwnScroll, reduceMotion],
  );
  // A card in the chat shows itself once it has drawn; the list keeps following
  // the latest, since the person didn't scroll away.
  useImperativeHandle(
    scrollRef,
    () => ({
      show: (messageId) => {
        const target = listRef.current?.querySelector(
          `[data-message-id="${CSS.escape(messageId)}"]`,
        );
        if (active && target) shownTop.current = scrollToNode(target);
      },
    }),
    [active, scrollToNode],
  );
  const scrollToLatest = useCallback(() => {
    startOwnScroll();
    // Scroll only the message list. scrollIntoView would also scroll every
    // ancestor, including the collapsing column's clip box mid-animation.
    const list = listRef.current;
    list?.scrollTo?.({ top: list.scrollHeight, behavior: "smooth" });
  }, [startOwnScroll]);

  // Follow the transcript only as it grows, not when a card's state changes.
  const count = turns?.length ?? 0;
  const lastTurn = turns?.[count - 1];
  const lastId = lastTurn?.id;
  const lastSteps = lastTurn?.steps?.length;
  const from = starts.map((turn) => `${turn.id} ${turn.oldest}`).join();
  const drawn = useRef({ from });
  useEffect(() => {
    // Older ones loading above leave the list where it is (see KeepPlace).
    const was = drawn.current;
    drawn.current = { from, lastId, lastSteps };
    if (
      was.from !== from &&
      was.lastId === lastId &&
      was.lastSteps === lastSteps
    )
      return;
    if (!active || !following) return;
    scrollToLatest();
  }, [
    count,
    from,
    lastId,
    lastSteps,
    running,
    canStop,
    active,
    following,
    scrollToLatest,
  ]);

  // Sending from any path (composer, a question card, Stop) and reopening the
  // console both return to the latest turn. Adjusted during render, so the next
  // paint already follows.
  // Older messages and steps loaded above are not new ones, whatever they hold.
  const [prev, setPrev] = useState({ running, active, from });
  if (prev.from !== from) {
    setSeenMessages(messageCount);
    setPrev({ ...prev, from });
  } else if (prev.running !== running || prev.active !== active) {
    // Reopened to show a message, it goes to that message instead.
    const reopened = active && !prev.active;
    if ((running && !prev.running) || reopened)
      setFollowing(!(reopened && search.asked));
    if (running && !prev.running) search.stop();
    setPrev({ running, active, from });
  }

  const handleScroll = () => {
    const list = listRef.current;
    if (!list || !active) return;
    const { scrollTop, scrollHeight, clientHeight } = list;
    // The list on its way to a message a card asked for: not the person scrolling away.
    const showing = shownTop.current != null && reader.isOwnScroll();
    if (!showing || Math.abs(scrollTop - shownTop.current) <= 1)
      shownTop.current = null;
    if (scrollHeight - scrollTop - clientHeight < NEAR_BOTTOM_PX) {
      // Not on the way up: the first steps of a smooth scroll to an earlier message are still near the bottom.
      if (scrollTop >= lastScrollRef.current.top) setFollowing(true);
    } else if (
      !showing &&
      scrollTop < lastScrollRef.current.top &&
      scrollHeight === lastScrollRef.current.height
    ) {
      // Only moving up counts as leaving: a big event can land mid smooth scroll
      // and put the list far from the bottom without the user doing anything. A
      // changed height means text rewrapped and moved the list, not the user.
      setFollowing(false);
      setSeenMessages(messageCount);
      reader.scrolled(true);
    } else if (
      scrollTop > lastScrollRef.current.top &&
      scrollHeight === lastScrollRef.current.height
    ) {
      reader.scrolled(false);
    }
    lastScrollRef.current = { top: scrollTop, height: scrollHeight };
  };

  // Frozen === the env is not Live yet, so the builder can't accept edits.
  // Keep typing enabled while building so users can draft messages; block send
  // with an inline note without clearing the draft. Permanently unavailable
  // chats (`unavailable`) stay disabled so users aren't invited to type into a
  // chat that never comes back.
  const locked = frozen || unavailable || !canEdit;
  const hardLocked = !canEdit || unavailable || answerWithOptions;
  const buildingBlocked = !hardLocked && (frozen || running);
  // An open question that takes only its options holds the composer too, saying so.
  const blocked = hardLocked || buildingBlocked;
  const reason = !canEdit
    ? WORKSPACE_COPY.viewer.chat
    : frozenReason || CONSOLE_COPY.frozen;
  const blockedSendMessage =
    frozenReason && frozenReason !== CONSOLE_COPY.frozen
      ? frozenReason
      : CONSOLE_COPY.blockedWhileBuilding;
  const [blockedSendNote, setBlockedSendNote] = useState(null);

  useEffect(() => {
    if (!buildingBlocked) setBlockedSendNote(null);
  }, [buildingBlocked]);

  const hasContent =
    draft.trim() ||
    scaffolds.length > 0 ||
    files.length > 0 ||
    knowledge.length > 0;
  const sendEnabled = Boolean(hasContent) && !hardLocked;
  const sendActive = sendEnabled && !buildingBlocked;

  // "Busy" drives the working indicator: the brief send round-trip (running) OR a
  // turn still in flight (canStop = a queued/responding message waiting on the
  // agent). Distinct from `blocked`, so the composer stays usable while waiting.
  // `working` narrows it when Stop also covers work that only waits.
  const busy = running || working;
  const checking = busy && Boolean(lastTurn?.steps?.[0]?.check);
  const hasNewMessage = !following && messageCount > seenMessages;
  const showJump = !following && (hasNewMessage || busy);
  // One button: Stop while there's something to stop, Send as soon as the user types.
  const showStop = onStop && (canStop || running) && !locked && !hasContent;

  const send = () => {
    const text = draft.trim();
    const scaffoldText = scaffolds.join(". ");
    const combined = [scaffoldText, text]
      .filter(Boolean)
      .join(scaffoldText && text ? ". " : "");
    if (!combined && !files.length && !knowledge.length) return;
    if (buildingBlocked) {
      setBlockedSendNote(blockedSendMessage);
      return;
    }
    if (hardLocked) return;
    setBlockedSendNote(null);
    dispatch({ type: "clear" });
    onDraftChange?.("");
    if (knowledge.length)
      onSend?.(combined, files, state.policyFiles, knowledge);
    else if (canChooseFilePurpose && files.length)
      onSend?.(combined, files, state.policyFiles);
    else onSend?.(combined, files);
  };

  return (
    <Stack sx={{ height: "100%", minWidth: 0 }}>
      {/* Same height as the workspace tab rail, so the two headers line up. */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          flexShrink: 0,
          pl: 2,
          pr: 1,
          height: ENV_TAB_RAIL_HEIGHT,
          boxSizing: "content-box",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box
          sx={{
            width: 24,
            height: 24,
            borderRadius: "4px",
            display: "grid",
            placeItems: "center",
            flexShrink: 0,
            bgcolor: "action.selected",
            color: "text.secondary",
          }}
        >
          <Iconify icon="solar:chat-round-line-linear" width={13} />
        </Box>
        <Box flex={1} minWidth={0}>
          <Typography
            role="status"
            noWrap
            sx={{ typography: "s1", color: "text.secondary" }}
          >
            {locked
              ? reason
              : stopping
                ? CONSOLE_COPY.stopping
                : checking
                  ? POST_BUILD_CHECK_LINE
                  : busy
                    ? CONSOLE_COPY.working
                    : CONSOLE_COPY.idle}
          </Typography>
        </Box>
        {onCollapse && (
          // Only while open, so the tooltip can't linger over the right pane
          // after a click hides the console.
          <CustomTooltip
            show={active}
            size="small"
            arrow
            title={CONSOLE_COPY.collapse}
          >
            <IconButton
              ref={collapseRef}
              aria-label={CONSOLE_COPY.collapse}
              onClick={onCollapse}
              size="small"
              sx={{ flexShrink: 0, color: "text.secondary" }}
            >
              <Iconify icon="solar:double-alt-arrow-left-linear" width={16} />
            </IconButton>
          </CustomTooltip>
        )}
      </Stack>

      <SearchStatus looking={search.looking} />
      {/* overflow-wrap is inherited, so every message, note, error and tool row
          below breaks a long unbroken token (a URL, an id, pasted JSON) instead
          of pushing out of the chat column. */}
      <Box
        ref={listRef}
        data-testid="builder-console-list"
        onScroll={handleScroll}
        {...reader.listProps}
        sx={{
          flex: 1,
          minWidth: 0,
          overflowY: "auto",
          overflowWrap: "anywhere",
          p: LIST_PADDING,
        }}
      >
        <KeepPlace
          listRef={listRef}
          from={from}
          following={following}
          duration={theme.transitions.duration.standard}
        >
          <Stack spacing={3}>
            {(turns || []).length === 0 && !busy ? (
              <Stack
                alignItems="center"
                spacing={1}
                sx={{ py: 6, opacity: 0.7 }}
              >
                <Box
                  sx={{
                    width: 36,
                    height: 36,
                    borderRadius: "50%",
                    display: "grid",
                    placeItems: "center",
                    bgcolor: "action.selected",
                    color: "text.secondary",
                  }}
                >
                  <Iconify icon="solar:chat-round-line-linear" width={17} />
                </Box>
                <Typography
                  sx={{
                    typography: "s1",
                    color: "text.secondary",
                    textAlign: "center",
                    maxWidth: 320,
                  }}
                >
                  {emptyMessage ||
                    (frozen ? CONSOLE_COPY.emptyFrozen : CONSOLE_COPY.empty)}
                </Typography>
              </Stack>
            ) : (
              (turns || []).map((turn) =>
                turn.role === "history" ? (
                  <Fragment key={turn.id}>
                    {turn.withoutSteps && <WithoutSteps aboveBar={showJump} />}
                    <OlderChat
                      turn={turn}
                      listRef={listRef}
                      aboveBar={showJump}
                      auto={active && !search.asked && autoLoads(turn)}
                    />
                    {turn.kind === "gap" && <GapLine />}
                  </Fragment>
                ) : (
                  <Turn key={turn.id} turn={turn} />
                ),
              )
            )}
          </Stack>
        </KeepPlace>
      </Box>

      <Box role="status" sx={visuallyHidden}>
        {hasNewMessage ? CONSOLE_COPY.newMessage : ""}
      </Box>
      {showJump && (
        <JumpToLatestBar
          hasNewMessage={hasNewMessage}
          onClick={() => {
            search.stop();
            setFollowing(true);
          }}
        />
      )}

      {/* Slot for anything a caller wants to pin above the composer (the intake
          questionnaire or the selection-context chip drops in here). */}
      {preComposer && <Box sx={{ px: 3, pb: 1 }}>{preComposer}</Box>}

      <Box sx={{ px: 3, pb: 3, pt: 1 }}>
        <Box
          sx={{
            p: 1.5,
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            transition: "border-color 0.15s ease",
            "&:focus-within": { borderColor: "primary.main" },
          }}
        >
          {scaffolds.length > 0 && (
            <Stack
              direction="row"
              spacing={0.75}
              sx={{ flexWrap: "wrap", rowGap: 0.75, mb: 1 }}
            >
              {scaffolds.map((s, i) => (
                <Stack
                  key={`${s}-${i}`}
                  direction="row"
                  alignItems="center"
                  spacing={0.5}
                  sx={{
                    pl: 1,
                    pr: 0.5,
                    py: 0.25,
                    borderRadius: "4px",
                    bgcolor: "action.selected",
                    maxWidth: "100%",
                  }}
                >
                  <Iconify
                    icon="solar:magic-stick-3-linear"
                    width={12}
                    sx={{ color: "text.secondary", flexShrink: 0 }}
                  />
                  <Typography
                    sx={{
                      typography: "s3",
                      fontWeight: 500,
                      color: "text.secondary",
                      maxWidth: 260,
                      whiteSpace: "nowrap",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                    }}
                  >
                    {s}
                  </Typography>
                  <IconButton
                    size="small"
                    aria-label={`Remove ${s}`}
                    onClick={() => dispatch({ type: "unscaffold", index: i })}
                    sx={{ p: 0, ml: 0.25 }}
                  >
                    <Iconify
                      icon="solar:close-circle-linear"
                      width={13}
                      sx={{ color: "text.disabled" }}
                    />
                  </IconButton>
                </Stack>
              ))}
            </Stack>
          )}

          {files.length > 0 && (
            <Stack
              direction="row"
              spacing={0.75}
              sx={{ flexWrap: "wrap", rowGap: 0.75, mb: 1 }}
            >
              {files.map((file, i) => (
                <Stack
                  key={`${file.name}-${file.size}`}
                  direction="row"
                  alignItems="center"
                  spacing={0.75}
                  sx={{
                    px: 1,
                    py: 0.5,
                    borderRadius: "4px",
                    border: "1px solid",
                    borderColor: "divider",
                    // Never wider than the composer: the file name truncates first.
                    maxWidth: "100%",
                    minWidth: 0,
                  }}
                >
                  <Iconify
                    icon="solar:paperclip-linear"
                    width={12}
                    sx={{ color: "text.secondary", flexShrink: 0 }}
                  />
                  <Typography
                    noWrap
                    title={file.name}
                    sx={{ typography: "s3", flex: 1, minWidth: 0 }}
                  >
                    {file.name}
                  </Typography>
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.secondary",
                      flexShrink: 0,
                    }}
                  >
                    {CONSOLE_COPY.fileSize(file.size)}
                  </Typography>
                  {canChooseFilePurpose &&
                    file.name.toLowerCase().endsWith(".pdf") && (
                      <FormControlLabel
                        label={
                          state.policyFiles.includes(file)
                            ? POLICY_LABEL
                            : "Reference"
                        }
                        sx={{
                          m: 0,
                          flexShrink: 0,
                          "& .MuiFormControlLabel-label": {
                            typography: "s3",
                            whiteSpace: "nowrap",
                          },
                        }}
                        control={
                          <Checkbox
                            size="small"
                            checked={state.policyFiles.includes(file)}
                            inputProps={{
                              "aria-label": `Use ${file.name} as policy`,
                            }}
                            onChange={(event) =>
                              dispatch({
                                type: "policy",
                                file,
                                checked: event.target.checked,
                              })
                            }
                          />
                        }
                      />
                    )}
                  <IconButton
                    size="small"
                    aria-label={`Remove ${file.name}`}
                    onClick={() => dispatch({ type: "unattach", index: i })}
                    sx={{ p: 0, ml: 0.25 }}
                  >
                    <Iconify
                      icon="solar:close-circle-linear"
                      width={13}
                      sx={{ color: "text.disabled" }}
                    />
                  </IconButton>
                </Stack>
              ))}
            </Stack>
          )}

          {knowledge.length > 0 && (
            <Stack
              direction="row"
              spacing={0.75}
              sx={{ flexWrap: "wrap", rowGap: 0.75, mb: 1 }}
            >
              {knowledge.map((item, i) => (
                <Stack
                  key={item.selection.kb_id}
                  direction="row"
                  alignItems="center"
                  spacing={0.75}
                  sx={{
                    px: 1,
                    py: 0.5,
                    borderRadius: "4px",
                    border: "1px solid",
                    borderColor: "divider",
                    maxWidth: "100%",
                    minWidth: 0,
                  }}
                >
                  <Iconify
                    icon="solar:document-text-linear"
                    width={12}
                    sx={{ color: "text.secondary", flexShrink: 0 }}
                  />
                  <Typography
                    noWrap
                    title={item.label}
                    sx={{ typography: "s3", flex: 1, minWidth: 0 }}
                  >
                    {item.label}
                  </Typography>
                  <IconButton
                    size="small"
                    aria-label={`Remove ${item.label}`}
                    onClick={() =>
                      dispatch({ type: "unattachKnowledge", index: i })
                    }
                    sx={{ p: 0, ml: 0.25 }}
                  >
                    <Iconify
                      icon="solar:close-circle-linear"
                      width={13}
                      sx={{ color: "text.disabled" }}
                    />
                  </IconButton>
                </Stack>
              ))}
            </Stack>
          )}

          {/* Row 1: the text field on its own line so long drafts get the full width. */}
          <TextField
            fullWidth
            multiline
            maxRows={8}
            variant="standard"
            placeholder={
              locked
                ? reason
                : answerWithOptions
                  ? CONSOLE_COPY.answerWithOptions
                  : CONSOLE_COPY.placeholder
            }
            value={draft}
            disabled={hardLocked}
            onChange={(e) => {
              dispatch({ type: "draft", value: e.target.value });
              onDraftChange?.(e.target.value);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                send();
              }
            }}
            InputProps={{
              disableUnderline: true,
              sx: { typography: "m3", px: 0.5, py: 0.5 },
            }}
          />

          {/* Row 2: toolbar: attach · flex-spacer · stop · send. */}
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.25}
            sx={{ mt: 0.5, pl: 0.25 }}
          >
            {/* Voice input disabled for now: the Web Speech API is blocked in
                Brave, so it only works in Chrome/Edge/Safari. Re-enable once a
                server-side transcription endpoint (record -> /audio/transcriptions)
                is wired so it works in every browser. VoiceInput.jsx is kept. */}
            {/* <VoiceInput onTranscript={(text) => dispatch({ type: "draft", value: text })} disabled={blocked} /> */}

            {attachHold && (
              <Tooltip title={attachHold} arrow>
                <span>
                  <IconButton
                    aria-label={CONSOLE_COPY.attach}
                    disabled
                    size="small"
                    sx={{ color: "text.secondary" }}
                  >
                    <Iconify icon="solar:paperclip-linear" width={16} />
                  </IconButton>
                </span>
              </Tooltip>
            )}
            {canAttach && !attachHold && (
              <CustomTooltip
                show={!blocked}
                size="small"
                arrow
                title={CONSOLE_COPY.attach}
              >
                <IconButton
                  aria-label={CONSOLE_COPY.attach}
                  disabled={blocked}
                  onClick={(event) =>
                    sourceMenu
                      ? setMenuAnchor(event.currentTarget)
                      : fileRef.current?.click()
                  }
                  size="small"
                  sx={{ color: "text.secondary" }}
                >
                  <Iconify icon="solar:paperclip-linear" width={16} />
                </IconButton>
              </CustomTooltip>
            )}
            {canAttach && sourceMenu && (
              <AddSourceMenu
                anchorEl={menuAnchor}
                onClose={() => setMenuAnchor(null)}
                limits={sourceMenu.limits}
                onAddFiles={(picked) =>
                  dispatch({ type: "attach", files: picked })
                }
                onAddKb={
                  sourceMenu.knowledgeBase ? () => setKbOpen(true) : undefined
                }
              />
            )}
            {kbOpen && (
              <KnowledgeBasePicker
                envId={sourceMenu?.envId}
                open
                onClose={() => setKbOpen(false)}
                onPick={(pick) => {
                  setKbOpen(false);
                  dispatch({
                    type: "attachKnowledge",
                    item: knowledgeSelectionOf(pick),
                  });
                }}
              />
            )}
            {canAttach && !sourceMenu && (
              <input
                ref={fileRef}
                hidden
                multiple
                type="file"
                accept={CONSOLE_COPY.attachAccept}
                onChange={(event) => {
                  const picked = Array.from(event.target.files || []);
                  // Cleared so a removed file can be picked again.
                  event.target.value = "";
                  if (picked.length)
                    dispatch({ type: "attach", files: picked });
                }}
              />
            )}

            <Box flex={1} />

            {showStop ? (
              <Box sx={{ position: "relative", display: "inline-flex" }}>
                {busy && <StopOrbit />}
                <IconButton
                  aria-label="Stop"
                  title={CONSOLE_COPY.stop}
                  disabled={running || stopping}
                  onClick={onStop}
                  size="small"
                  sx={{
                    color: "text.secondary",
                    border: "1px solid",
                    borderColor: busy ? "transparent" : "divider",
                  }}
                >
                  <Iconify icon="solar:stop-bold" width={13} />
                </IconButton>
              </Box>
            ) : (
              <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.chat}>
                <IconButton
                  aria-label="Send"
                  disabled={!sendEnabled}
                  onClick={send}
                  size="small"
                  sx={{
                    bgcolor: sendActive ? "primary.main" : undefined,
                    color: sendActive
                      ? "primary.contrastText"
                      : sendEnabled
                        ? "text.secondary"
                        : undefined,
                    "&:hover": {
                      bgcolor: sendActive
                        ? "primary.dark"
                        : sendEnabled
                          ? "action.hover"
                          : undefined,
                    },
                    "&.Mui-disabled": {
                      bgcolor: "action.selected",
                      color: "text.disabled",
                    },
                  }}
                >
                  <Iconify icon="solar:arrow-up-bold" width={15} />
                </IconButton>
              </ViewerLock>
            )}
          </Stack>
          {blockedSendNote && (
            <Typography
              data-testid="builder-send-blocked-note"
              role="status"
              variant="s2"
              color="text.secondary"
              sx={{ mt: 0.5, px: 0.5 }}
            >
              {blockedSendNote}
            </Typography>
          )}
        </Box>
      </Box>
    </Stack>
  );
}

BuilderConsole.propTypes = {
  emptyMessage: PropTypes.string,
  turns: PropTypes.array,
  running: PropTypes.bool,
  onSend: PropTypes.func,
  onStop: PropTypes.func,
  canStop: PropTypes.bool,
  working: PropTypes.bool,
  // A Stop is on its way.
  stopping: PropTypes.bool,
  preComposer: PropTypes.node,
  frozen: PropTypes.bool,
  frozenReason: PropTypes.string,
  // Permanently unavailable chat (e.g. run without a saved workspace); keeps composer disabled.
  unavailable: PropTypes.bool,
  initialDraft: PropTypes.string,
  onDraftChange: PropTypes.func,
  // The open question takes only one of its options; free text is held.
  answerWithOptions: PropTypes.bool,
  // Shows the paperclip; `onSend` then gets `(text, files)`.
  canAttach: PropTypes.bool,
  attachHold: PropTypes.string,
  canChooseFilePurpose: PropTypes.bool,
  // The paperclip opens the Add source menu: upload under `limits`, and the
  // Knowledge base picker for `envId` when `knowledgeBase` is on.
  sourceMenu: PropTypes.shape({
    envId: PropTypes.string,
    limits: PropTypes.object,
    knowledgeBase: PropTypes.bool,
    // Gets a function that opens the Knowledge base picker.
    openRef: PropTypes.shape({ current: PropTypes.any }),
  }),
  onCollapse: PropTypes.func,
  // Attached to the collapse button so focus can return to it on reopen.
  collapseRef: PropTypes.oneOfType([
    PropTypes.func,
    PropTypes.shape({ current: PropTypes.any }),
  ]),
  // Gets `show(messageId)`, which scrolls that message's top into view.
  scrollRef: PropTypes.shape({ current: PropTypes.any }),
  active: PropTypes.bool,
};
