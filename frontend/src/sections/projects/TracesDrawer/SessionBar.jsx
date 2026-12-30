import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Divider,
  IconButton,
  Menu,
  MenuItem,
  Popover,
  Tooltip,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import ObserveCommentsButton from "src/components/observeComments/ObserveCommentsButton";
import { ShareDialog } from "src/components/share-dialog";
import { CaptureCoverageNotice } from "src/components/traceDetail/TraceDetailPanel";
import { copyToClipboard } from "src/utils/utils";
import { Press } from "./reader/ReaderParts";
import { detailsSx, kbdSx } from "./screenStyles";
import { cap, dateOf, factsLine } from "./screenWords";

// The bar of the session screen. Left: where one is in which list, and what
// is known of the session as a whole, always at the same place. Right: what
// is done with it, then Prev, Next and Close.

const DOWN = "solar:alt-arrow-down-linear";

// Named only where there is a reading, and this person may answer it.
const JUDGE = "R, W";
const KEYS = [
  ["J, K", "Next, previous session"],
  ["Shift J, Shift K", "Next, previous turn"],
  ["O", "Open the trace of the turn one is on"],
  ["/", "Search"],
  ["A", "Annotate"],
  [JUDGE, "In the AI's reading: right, wrong"],
  ["1 to 9", "Answer a label and go on"],
  ["Esc", "Close what is open"],
];

/** The exact values. Each can be selected, and a click copies it. */
export function SessionDetails({ rows }) {
  return (
    <Box component="dl" sx={detailsSx}>
      {rows.map(({ label, value, copy, to, toName }) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>
            <Tooltip title="Copy" arrow placement="top" describeChild>
              <button
                type="button"
                className="val"
                onClick={() => {
                  if (String(window.getSelection?.() ?? "")) return;
                  copyToClipboard(copy ?? value);
                  enqueueSnackbar("Copied", { variant: "success" });
                }}
              >
                <span>{value}</span>
                <Iconify icon="solar:copy-linear" width={12} />
              </button>
            </Tooltip>
            {to && (
              <Tooltip title={toName} arrow>
                <IconButton
                  className="there"
                  component={RouterLink}
                  to={to}
                  aria-label={toName}
                >
                  <Iconify icon="solar:arrow-right-up-linear" width={12} />
                </IconButton>
              </Tooltip>
            )}
          </dd>
        </div>
      ))}
    </Box>
  );
}
SessionDetails.propTypes = {
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      value: PropTypes.string.isRequired,
      copy: PropTypes.string,
      to: PropTypes.string,
      toName: PropTypes.string,
    }),
  ).isRequired,
};

function Facts({ facts, unit, details, coverage }) {
  const [anchor, setAnchor] = useState(null);
  const items = factsLine(facts, unit);
  // Before its first fact is known the line says what this is.
  const named = !dateOf(facts?.startedAt);
  return (
    <>
      <Tooltip title="Exact values and the ID" arrow>
        <Press
          className="fline"
          aria-haspopup="dialog"
          aria-expanded={Boolean(anchor)}
          aria-label={[`Details of this ${unit}`, items.join(", ")]
            .filter(Boolean)
            .join(": ")}
          onClick={(event) => setAnchor(event.currentTarget)}
        >
          <span className="fl2" data-testid="session-facts">
            {named && <b>{cap(unit)}</b>}
            {items.map((item, k) =>
              k === 0 && !named ? (
                <b key={item}>{item}</b>
              ) : (
                <span key={item}>{item}</span>
              ),
            )}
          </span>
          <Iconify icon={DOWN} width={12} />
        </Press>
      </Tooltip>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-label": `Details of this ${unit}`,
            sx: {
              width: 392,
              maxWidth: "calc(100vw - 16px)",
              p: "12px 8px 12px 16px",
            },
          },
        }}
      >
        <SessionDetails rows={details} />
        {coverage && (
          <Box sx={{ mt: "8px", mr: "8px" }}>
            <CaptureCoverageNotice coverage={coverage} />
          </Box>
        )}
      </Popover>
    </>
  );
}
Facts.propTypes = {
  facts: PropTypes.object,
  unit: PropTypes.string.isRequired,
  details: PropTypes.array.isRequired,
  coverage: PropTypes.object,
};

function KeysBox({ anchor, judges = false, onClose }) {
  const rows = KEYS.filter(([keys]) => judges || keys !== JUDGE);
  return (
    <Popover
      open={Boolean(anchor)}
      anchorEl={anchor}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{
        paper: {
          role: "dialog",
          "aria-label": "Keyboard shortcuts",
          tabIndex: -1,
          sx: { minWidth: 300, p: "12px 16px" },
        },
      }}
    >
      <Box
        component="dl"
        sx={{
          m: 0,
          display: "grid",
          gap: "8px",
          typography: "reading_side",
          "& > div": {
            display: "flex",
            justifyContent: "space-between",
            gap: "24px",
          },
          "& dt": { color: "text.secondary" },
          "& dd": { m: 0, flex: "none", display: "flex", gap: "4px" },
          "& kbd": kbdSx,
        }}
      >
        {rows.map(([keys, does]) => (
          <div key={keys}>
            <dt>{does}</dt>
            <dd>
              {keys.split(", ").map((key) => (
                <kbd key={key}>{key}</kbd>
              ))}
            </dd>
          </div>
        ))}
      </Box>
    </Popover>
  );
}
KeysBox.propTypes = {
  anchor: PropTypes.any,
  judges: PropTypes.bool,
  onClose: PropTypes.func,
};

/** The menu. A line of it: `{id, text, on, onClick, to, href, key, busy}`,
 * `on` for one that is switched; null is a line between two groups. */
function More({ groups, buttonRef }) {
  const [anchor, setAnchor] = useState(null);
  const items = groups
    .map((group) => group.filter(Boolean))
    .filter((group) => group.length > 0);
  return (
    <>
      <Tooltip title="More" arrow>
        <IconButton
          ref={buttonRef}
          aria-label="More"
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
        >
          <Iconify icon="solar:menu-dots-bold" width={16} />
        </IconButton>
      </Tooltip>
      <Menu
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { minWidth: 200 } } }}
      >
        {items.flatMap((group, k) => [
          k > 0 && <Divider key={`line-${group[0].id}`} />,
          ...group.map((item) => {
            const link =
              (item.to && { component: RouterLink, to: item.to }) ||
              (item.href && {
                component: "a",
                href: item.href,
                target: "_blank",
                rel: "noopener",
              });
            const switched = item.on !== undefined;
            return (
              <MenuItem
                key={item.id}
                {...link}
                disabled={item.busy}
                role={switched ? "menuitemcheckbox" : "menuitem"}
                aria-checked={switched ? item.on : undefined}
                sx={{ justifyContent: "space-between", gap: "12px" }}
                onClick={() => {
                  // While the menu fades out its lines still take a click: the
                  // second one of a double click.
                  if (!anchor) return;
                  setAnchor(null);
                  item.onClick?.();
                }}
              >
                {item.text}
                {item.on && (
                  <Iconify
                    icon="solar:check-linear"
                    width={14}
                    sx={{ color: "var(--ds-icon-default)" }}
                  />
                )}
                {item.key && (
                  <Box component="kbd" sx={kbdSx}>
                    {item.key}
                  </Box>
                )}
              </MenuItem>
            );
          }),
        ])}
      </Menu>
    </>
  );
}
More.propTypes = {
  groups: PropTypes.array.isRequired,
  buttonRef: PropTypes.any,
};

function Step({ step, id, name, waiting, failed, onStep }) {
  const next = step > 0;
  const word = next ? "Next" : "Previous";
  const key = next ? "J" : "K";
  return (
    <Tooltip title={`${word} (${key})${name ? `: ${name}` : ""}`} arrow>
      {/* A disabled button gives its tooltip no event. */}
      <span>
        <Button
          variant="outlined"
          color="inherit"
          size="medium"
          data-step={step}
          disabled={!id && !waiting && !failed}
          // It waits for its neighbour, or asks for it again, and does not say
          // there is none.
          aria-busy={waiting || undefined}
          aria-keyshortcuts={key}
          startIcon={
            <Iconify
              icon={next ? DOWN : "solar:alt-arrow-up-linear"}
              width={14}
            />
          }
          onClick={(event) => onStep(step, event.detail === 0)}
        >
          {next ? "Next" : "Prev"}
        </Button>
      </span>
    </Tooltip>
  );
}
Step.propTypes = {
  step: PropTypes.oneOf([-1, 1]).isRequired,
  id: PropTypes.string,
  name: PropTypes.string,
  waiting: PropTypes.bool,
  failed: PropTypes.bool,
  onStep: PropTypes.func.isRequired,
};

/**
 * `walk` is what Prev and Next go through, null where there is no list:
 * `{prevId, nextId, waiting, place, spoken, names, onList, listOpen}`;
 * `place` is "6 of 58", a button where there is a list to open.
 */
export default function SessionBar({
  unit = "session",
  sessionId,
  projectId,
  facts = null,
  details,
  coverage = null,
  resting = true,
  gone = false,
  walk = null,
  onStep,
  onCopyLink = null,
  menu,
  moreRef,
  keysAnchor = null,
  judges = false,
  onKeys,
  shareOpen = false,
  onShare,
  onClose,
  closeLabel = "Close (Esc)",
}) {
  const place = walk?.place;
  return (
    <header className="bar">
      {place &&
        (walk.onList ? (
          <Tooltip title={walk.listOf ?? ""} arrow describeChild>
            <Press
              className="nth"
              data-list=""
              aria-expanded={Boolean(walk.listOpen)}
              aria-label={`${walk.spoken}: show the list`}
              onClick={walk.onList}
            >
              <span>{place}</span>
              <Iconify icon={DOWN} width={12} />
            </Press>
          </Tooltip>
        ) : (
          <span className="nth" aria-label={walk.spoken}>
            {place}
          </span>
        ))}
      {gone ? (
        <span className="fline">{cap(unit)}</span>
      ) : (
        <Facts
          facts={facts}
          unit={unit}
          details={details}
          coverage={coverage}
        />
      )}
      <span className="tools1">
        {!gone && unit === "session" && (
          <ObserveCommentsButton
            projectId={projectId}
            targetType="session"
            targetId={sessionId}
            counts={resting}
            hideZero
            sx={{ height: 28, minWidth: 28 }}
          />
        )}
        {!gone && onCopyLink && (
          <Tooltip title="Copy link" arrow>
            <IconButton
              className="far"
              aria-label="Copy link"
              onClick={() => onCopyLink()}
            >
              <Iconify icon="solar:link-linear" width={16} />
            </IconButton>
          </Tooltip>
        )}
        {!gone && <More groups={menu} buttonRef={moreRef} />}
      </span>
      {walk && (
        <span className="walk">
          <Step
            step={-1}
            id={walk.prevId}
            name={walk.names?.prev}
            waiting={walk.waiting}
            failed={walk.failed}
            onStep={onStep}
          />
          <Step
            step={1}
            id={walk.nextId}
            name={walk.names?.next}
            waiting={walk.waiting}
            failed={walk.failed}
            onStep={onStep}
          />
        </span>
      )}
      {onClose && (
        <Tooltip title={closeLabel} arrow>
          <IconButton aria-label={closeLabel} onClick={onClose}>
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Tooltip>
      )}
      <KeysBox
        anchor={keysAnchor}
        judges={judges}
        onClose={() => onKeys(null)}
      />
      {shareOpen && (
        <ShareDialog
          open
          onClose={() => onShare(false)}
          resourceType="session"
          resourceId={sessionId}
          projectId={projectId}
        />
      )}
    </header>
  );
}
SessionBar.propTypes = {
  unit: PropTypes.oneOf(["session", "run", "call"]),
  sessionId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  facts: PropTypes.object,
  details: PropTypes.array.isRequired,
  coverage: PropTypes.object,
  // The words are on the screen, and none are on their way: what stands
  // around them may be asked for now.
  resting: PropTypes.bool,
  // It is not there, or not here: only its name and the way out stand.
  gone: PropTypes.bool,
  walk: PropTypes.object,
  onStep: PropTypes.func,
  onCopyLink: PropTypes.func,
  // Groups of lines, see More.
  menu: PropTypes.arrayOf(PropTypes.array).isRequired,
  moreRef: PropTypes.any,
  keysAnchor: PropTypes.any,
  // There is a reading this person may answer.
  judges: PropTypes.bool,
  onKeys: PropTypes.func,
  shareOpen: PropTypes.bool,
  onShare: PropTypes.func,
  onClose: PropTypes.func,
  closeLabel: PropTypes.string,
};
