import PropTypes from "prop-types";
import {
  Fragment,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import { Box, Stack, Typography, IconButton } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { visuallyHidden } from "@mui/utils";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";

import { ENV_TAB_RAIL_HEIGHT } from "../../environmentOptions";
import { POST_BUILD_CHECK_LINE } from "src/api/simulate-environments/conversationProjection";
import { CONSOLE_COPY, LIST_PADDING } from "../build.constants";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../workspace/workspace.constants";
import Composer from "./Composer";
import KeepPlace from "./KeepPlace";
import OlderChat, { GapLine, WithoutSteps } from "./OlderChat";
import SearchStatus from "./SearchStatus";
import useOpenAtMessage from "./useOpenAtMessage";
import useReaderScroll from "./useReaderScroll";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import { JumpToLatestBar } from "./BuilderProgress";
import { Turn } from "./ConsoleTurn";
import { mergeActivityTurns } from "./stepGroups";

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
 * @typedef {object} BuilderConsoleProps
 * @property {object[]} [turns]
 * @property {boolean} [running]
 * @property {(text: string, files?: File[], policyFiles?: File[], knowledge?: object[]) => void} [onSend]
 * @property {() => void} [onStop]
 * @property {boolean} [canStop]
 * @property {boolean} [working]
 * @property {boolean} [stopping]
 * @property {import("react").ReactNode} [preComposer]
 * @property {string} [emptyMessage]
 * @property {boolean} [frozen]
 * @property {string} [frozenReason]
 * @property {boolean} [unavailable]
 * @property {string} [initialDraft]
 * @property {(draft: string) => void} [onDraftChange]
 * @property {boolean} [answerWithOptions]
 * @property {boolean} [canAttach]
 * @property {string} [attachHold]
 * @property {boolean} [canChooseFilePurpose]
 * @property {object} [sourceMenu]
 * @property {() => void} [onCollapse]
 * @property {import("react").Ref<HTMLButtonElement>} [collapseRef]
 * @property {import("react").MutableRefObject<{ show: (messageId: string) => void } | null>} [scrollRef]
 * @property {boolean} [active]
 */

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
 * `frozen` locks the composer until the environment is Live: it blocks input
 * the same way `running` does, but stays blocked until the env finishes
 * building rather than until the last message returns.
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
 *
 * @param {BuilderConsoleProps} props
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
  const { canEdit } = useSimulationAccess();
  const theme = useTheme();
  const listRef = useRef(null);
  const displayTurns = useMemo(() => mergeActivityTurns(turns), [turns]);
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

  const locked = frozen || !canEdit;
  const reason = !canEdit
    ? WORKSPACE_COPY.viewer.chat
    : frozenReason || CONSOLE_COPY.frozen;
  // "Busy" drives the working indicator: the brief send round-trip (running) OR a
  // turn still in flight (canStop = a queued/responding message waiting on the
  // agent). Distinct from `blocked`, so the composer stays usable while waiting.
  // `working` narrows it when Stop also covers work that only waits.
  const busy = running || working;
  const activeStep = busy ? lastTurn?.steps?.[0] : null;
  const statusLine = activeStep?.check
    ? POST_BUILD_CHECK_LINE
    : activeStep?.statusLine || null;
  const hasNewMessage = !following && messageCount > seenMessages;
  const showJump = !following && (hasNewMessage || busy);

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
          <Iconify icon="solar:chat-round-line-linear" width={12} />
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
                : statusLine
                  ? statusLine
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
              <Iconify icon="solar:double-alt-arrow-left-linear" width={14} />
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
                  <Iconify icon="solar:chat-round-line-linear" width={15} />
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
              displayTurns.map((turn) =>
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

      <Composer
        initialDraft={initialDraft}
        onDraftChange={onDraftChange}
        onSend={onSend}
        onStop={onStop}
        canStop={canStop}
        running={running}
        busy={busy}
        stopping={stopping}
        frozen={frozen}
        frozenReason={frozenReason}
        locked={locked}
        reason={reason}
        unavailable={unavailable}
        answerWithOptions={answerWithOptions}
        canAttach={canAttach}
        attachHold={attachHold}
        canChooseFilePurpose={canChooseFilePurpose}
        sourceMenu={sourceMenu}
      />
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
