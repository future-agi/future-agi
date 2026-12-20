import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Link,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { visuallyHidden } from "@mui/utils";
import Iconify from "src/components/iconify";
import { askLink } from "src/sections/projects/observeHandoff";
import PairTraces from "./PairTraces";
import { changedLine, hasLines } from "./changedLine";
import { seeAllSeed, seeAllText } from "./whyBehaviour";

// One matched pair side by side: the run before the change and the run
// after it, each as a short transcript, with the turn that differs marked by
// a bar on its left and named for screen readers. The pair is one that went
// worse, so on the after side that turn is in the failure colour; for a new
// eval it stays neutral, since neither run is a failure of the agent. Each
// side opens its trace, and when the page shows the prompt diff the failing
// turn links to the changed line. The page draws it only from a saved pair;
// it never makes one up, so without one there is no example.
//
// With both runs' trace ids, a Transcript | Trace switch on the title row
// shows the two runs' span trees instead (read only once Trace is picked).
// "See all N", N the pairs that went worse, opens the hub's Ask with the
// question of whether each trace after the change failed the same way.

const DIFFERS = "This turn differs.";
const FAILED = "This turn differs. This run failed.";
const FLASH_MS = 1300;

// The prompt diff the failing turn links to. The diff is drawn elsewhere on
// the page, and only for a prompt change. Where the page marks the part that
// shows the leading change, only that part's diff counts; otherwise the
// first diff on the page with a changed line does. Inside it the link points
// at the line the failing reply follows (changedLine), or at the whole diff
// when no line is clearly it.
const DIFF = '[data-testid="why-prompt-diff"]';
const diffIn = (root) => {
  const diffs = root.matches?.(DIFF)
    ? [root]
    : Array.from(root.querySelectorAll(DIFF));
  return diffs.find(hasLines) ?? null;
};
const diffOf = (eventId) => {
  if (!eventId) return diffIn(document);
  const own = Array.from(document.querySelectorAll("[data-event]")).filter(
    (node) => node.getAttribute("data-event") === eventId,
  );
  if (!own.length) return diffIn(document);
  return own.map(diffIn).find(Boolean) ?? null;
};
const diffLine = (eventId, reply) => {
  const diff = diffOf(eventId);
  return diff ? changedLine(diff, reply) : null;
};

// Whether the page shows a diff line to link to, kept up to date as the
// page's parts open and close.
function useDiffOnPage(enabled, eventId) {
  const [present, setPresent] = useState(false);
  useEffect(() => {
    if (!enabled) {
      setPresent(false);
      return undefined;
    }
    const check = () => setPresent(Boolean(diffOf(eventId)));
    check();
    if (typeof MutationObserver === "undefined") return undefined;
    const observer = new MutationObserver(check);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [enabled, eventId]);
  return present;
}

// Scrolls to the diff line, moves focus to it and outlines it for a moment.
// The line's own outline comes back afterwards, and on unmount; a tab stop
// added for the focus goes once focus leaves the line, so focus is not
// dropped to the page.
function useFlashDiffLine(eventId, reply) {
  const theme = useTheme();
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const flashed = useRef(null);
  const restore = useCallback(() => {
    const current = flashed.current;
    if (!current) return;
    flashed.current = null;
    clearTimeout(current.timer);
    const { line } = current;
    line.style.outline = current.outline;
    line.style.outlineOffset = current.offset;
    delete line.dataset.flash;
    if (!current.addedTabIndex) return;
    if (line === document.activeElement) {
      line.addEventListener("blur", () => line.removeAttribute("tabindex"), {
        once: true,
      });
    } else {
      line.removeAttribute("tabindex");
    }
  }, []);
  useEffect(() => restore, [restore]);
  return useCallback(() => {
    const line = diffLine(eventId, reply);
    if (!line) return;
    restore();
    const addedTabIndex = !line.hasAttribute("tabindex");
    flashed.current = {
      line,
      outline: line.style.outline,
      offset: line.style.outlineOffset,
      addedTabIndex,
      timer: setTimeout(restore, FLASH_MS),
    };
    if (addedTabIndex) line.setAttribute("tabindex", "-1");
    line.dataset.flash = "true";
    line.style.outline = `2px solid ${theme.palette.primary.main}`;
    line.style.outlineOffset = "-2px";
    line.scrollIntoView?.({
      behavior: reduceMotion ? "auto" : "smooth",
      block: "center",
    });
    line.focus?.({ preventScroll: true });
  }, [eventId, reply, reduceMotion, restore, theme]);
}

const traceHref = (projectId, traceId) =>
  `/dashboard/observe/${encodeURIComponent(projectId)}/trace/${encodeURIComponent(traceId)}`;

function Side({ which, side, first, failed, href, onChangedLine }) {
  return (
    <Box
      data-testid={`why-example-${which.toLowerCase()}`}
      sx={{
        p: 1.5,
        minWidth: 0,
        borderLeft: first ? "none" : "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ mb: 1, minWidth: 0 }}
      >
        <Typography variant="m3">{which}</Typography>
        {side.label && (
          <Tooltip title={side.label}>
            <Typography
              variant="s3"
              noWrap
              tabIndex={0}
              sx={{ minWidth: 0, color: "text.tertiary" }}
            >
              {side.label}
            </Typography>
          </Tooltip>
        )}
        {href && (
          <Button
            component={RouterLink}
            to={href}
            variant="outlined"
            color="inherit"
            size="small"
            aria-label={`Open the ${which.toLowerCase()} trace`}
            sx={{ ml: "auto", flexShrink: 0 }}
          >
            Open
          </Button>
        )}
      </Stack>
      <Stack gap={1}>
        {side.turns.map((turn, index) => {
          const fails = failed && turn.differs;
          return (
            <Box
              key={index}
              data-differs={turn.differs ? "true" : "false"}
              data-fails={fails ? "true" : "false"}
              data-testid="why-example-turn"
              sx={{
                px: 1,
                py: 0.5,
                borderRadius: "4px",
                borderLeftWidth: 2,
                borderLeftStyle: "solid",
                borderLeftColor: fails
                  ? "status.danger.solid"
                  : turn.differs
                    ? "text.primary"
                    : "transparent",
                bgcolor: fails
                  ? "status.danger.bg"
                  : turn.differs
                    ? "action.selected"
                    : "transparent",
              }}
            >
              {turn.differs && (
                <Box component="span" sx={visuallyHidden}>
                  {fails ? FAILED : DIFFERS}
                </Box>
              )}
              {turn.role && (
                <Typography
                  variant="s3"
                  component="p"
                  sx={{ color: "text.tertiary" }}
                >
                  {turn.role}
                </Typography>
              )}
              <Typography
                variant="s1"
                component="p"
                sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
              >
                {turn.text}
              </Typography>
              {fails && onChangedLine && (
                <Link
                  component="button"
                  type="button"
                  variant="s3"
                  underline="hover"
                  onClick={onChangedLine}
                  sx={{
                    mt: 0.5,
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 0.5,
                  }}
                >
                  <Iconify icon="solar:notes-linear" width={14} aria-hidden />
                  Changed line
                </Link>
              )}
            </Box>
          );
        })}
      </Stack>
    </Box>
  );
}

Side.propTypes = {
  which: PropTypes.string.isRequired,
  side: PropTypes.shape({
    label: PropTypes.string,
    traceId: PropTypes.string,
    turns: PropTypes.arrayOf(
      PropTypes.shape({
        role: PropTypes.string,
        text: PropTypes.string.isRequired,
        differs: PropTypes.bool,
      }),
    ).isRequired,
  }).isRequired,
  first: PropTypes.bool,
  failed: PropTypes.bool,
  href: PropTypes.string,
  onChangedLine: PropTypes.func,
};

const VIEW = Object.freeze({ TRANSCRIPT: "transcript", TRACE: "trace" });

export default function ExamplePair({
  pair,
  projectId = null,
  eventId = null,
  measurement = false,
  explanation = null,
  worseRuns = 0,
}) {
  const navigate = useNavigate();
  const [view, setView] = useState(VIEW.TRANSCRIPT);
  const diffOnPage = useDiffOnPage(!measurement, eventId);
  const failing = pair.after.turns.find((turn) => turn.differs)?.text ?? "";
  const flash = useFlashDiffLine(eventId, failing);
  const hrefOf = (side) =>
    projectId && side.traceId ? traceHref(projectId, side.traceId) : null;
  const traces = Boolean(
    projectId && pair.before.traceId && pair.after.traceId,
  );
  const seeAll =
    projectId && worseRuns > 0 && seeAllSeed(explanation) ? worseRuns : 0;
  // The link is built on click: building one keeps its seed in session
  // storage.
  const openAsk = () => {
    const seed = seeAllSeed(explanation);
    if (projectId && seed) {
      // Its run leads back here, to the explanation it was asked from.
      const { pathname = "", search = "" } = globalThis.location || {};
      const back = {
        label: "Back to the explanation",
        href: `${pathname}${search}`,
        from: "From the explanation",
      };
      navigate(askLink(projectId, { ...seed, back }, { target: "hub" }));
    }
  };
  return (
    <Box data-testid="why-example-pair">
      <Stack direction="row" alignItems="center" gap={1} sx={{ mb: 1 }}>
        <Typography variant="m3" component="h4">
          One example
        </Typography>
        {traces && (
          <ToggleButtonGroup
            exclusive
            size="small"
            value={view}
            onChange={(_, value) => value && setView(value)}
            aria-label="Show the example as"
          >
            <ToggleButton value={VIEW.TRANSCRIPT}>Transcript</ToggleButton>
            <ToggleButton value={VIEW.TRACE}>Trace</ToggleButton>
          </ToggleButtonGroup>
        )}
        {seeAll > 0 && (
          <Tooltip
            title="Ask this of every trace after the change"
            describeChild
          >
            <Link
              component="button"
              type="button"
              variant="s1"
              underline="hover"
              onClick={openAsk}
              data-testid="why-example-see-all"
              sx={{ ml: "auto" }}
            >
              {seeAllText(seeAll)}
            </Link>
          </Tooltip>
        )}
      </Stack>
      {traces && view === VIEW.TRACE ? (
        <PairTraces
          pair={pair}
          projectId={projectId}
          hrefs={{ before: hrefOf(pair.before), after: hrefOf(pair.after) }}
        />
      ) : (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Side
            which="Before"
            side={pair.before}
            href={hrefOf(pair.before)}
            first
          />
          <Side
            which="After"
            side={pair.after}
            href={hrefOf(pair.after)}
            failed={!measurement}
            onChangedLine={diffOnPage ? flash : null}
          />
        </Box>
      )}
    </Box>
  );
}

ExamplePair.propTypes = {
  /** examplePairOf(result): both sides with at least one turn. */
  pair: PropTypes.shape({
    before: PropTypes.object.isRequired,
    after: PropTypes.object.isRequired,
  }).isRequired,
  /** The explanation's project, for each side's trace. */
  projectId: PropTypes.string,
  /** The leading change, whose prompt diff the changed-line link opens. */
  eventId: PropTypes.string,
  /** A new eval: the same runs scored twice, drawn without a failure colour. */
  measurement: PropTypes.bool,
  /** The explanation, whose scope and windows "See all" asks about. */
  explanation: PropTypes.object,
  /** The matched pairs that went worse: the N of "See all N". */
  worseRuns: PropTypes.number,
};
