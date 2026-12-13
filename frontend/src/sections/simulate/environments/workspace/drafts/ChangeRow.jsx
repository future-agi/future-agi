import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Collapse,
  IconButton,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { REVIEW_COPY as COPY } from "../workspace.constants";
import ChangeDecision from "./ChangeDecision";
import {
  diffLines,
  rejectBlock,
  restoreBlock,
  sourceLine,
  sourceLink,
} from "./reviewView";

const DIFF_LINES_SHOWN = 12;
// A long file name gives way before the row's title does.
const LINK_MAX_WIDTH = 200;

const SIGN_COLOR = {
  "+": "status.success.fg",
  "−": "status.danger.fg",
  "~": "text.secondary",
};

const clock = (iso) =>
  iso
    ? new Date(iso).toLocaleTimeString("en-US", {
        hour: "numeric",
        minute: "2-digit",
      })
    : "";

const rowText = (row) => (Number.isInteger(row) ? COPY.fileRow(row) : null);

const sourceText = (source) => {
  if (!source) return COPY.noSource;
  const line = sourceLine(source);
  const from = {
    chat: COPY.fromChat,
    file: COPY.fromFile(line.file),
    hand: COPY.byHand,
    update: COPY.fromUpdate,
  }[line.kind];
  return [from, rowText(line.row), clock(line.at)].filter(Boolean).join(" · ");
};

const linkText = (link) => {
  if (link.kind === "chat") return COPY.openInChat;
  if (!link.file) return COPY.open;
  return [COPY.openFile(link.file), rowText(link.row)]
    .filter(Boolean)
    .join(" · ");
};

function DiffLine({ line }) {
  return (
    <Stack direction="row" spacing={1} alignItems="baseline">
      <Typography
        sx={{
          typography: "code_sm",
          fontWeight: 600,
          color: SIGN_COLOR[line.sign],
          width: 10,
          flexShrink: 0,
        }}
      >
        {line.sign}
      </Typography>
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          width: 92,
          flexShrink: 0,
        }}
      >
        {line.field}
      </Typography>
      <Box sx={{ minWidth: 0 }}>
        {line.before && (
          <Typography
            sx={{
              typography: "code_sm",
              color: "text.tertiary",
              textDecoration: "line-through",
              wordBreak: "break-word",
            }}
          >
            {line.before}
          </Typography>
        )}
        <Typography
          sx={{
            typography: "code_sm",
            color: "text.primary",
            wordBreak: "break-word",
          }}
        >
          {line.text}
        </Typography>
      </Box>
    </Stack>
  );
}
DiffLine.propTypes = {
  line: PropTypes.shape({
    sign: PropTypes.string,
    field: PropTypes.string,
    before: PropTypes.string,
    text: PropTypes.string,
  }).isRequired,
};

/** One unsaved change: what it is, where it came from, its diff and its Undo. */
export default function ChangeRow({
  change,
  changes,
  canEdit,
  disabled = false,
  onDecide,
  onOpen,
}) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [expanded, setExpanded] = useState(false);
  const lines = diffLines(change);
  const source = change.sources?.[0];
  const heldFromReject = rejectBlock(change, changes);
  const heldFromRestore = restoreBlock(change, changes);
  const rejected = change.decision === "rejected";
  const link = sourceLink(source);
  return (
    <Box
      data-testid={`change-${change.id}`}
      sx={{ "& + &": { borderTop: "1px solid", borderColor: "divider" } }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ px: 1.5, minHeight: 44, py: 0.5 }}
      >
        {/* Only a change with lines to show gets a chevron; the rest keep its space so summaries line up. */}
        <IconButton
          size="small"
          aria-label={expanded ? COPY.hideChange : COPY.showChange}
          aria-expanded={expanded}
          aria-hidden={!lines.length || undefined}
          disabled={!lines.length}
          tabIndex={lines.length ? undefined : -1}
          onClick={() => setExpanded((open) => !open)}
          sx={{
            flexShrink: 0,
            ml: -0.5,
            visibility: lines.length ? "visible" : "hidden",
          }}
        >
          <Iconify
            icon="solar:alt-arrow-right-linear"
            width={14}
            sx={{
              color: "text.tertiary",
              transition: (theme) => theme.transitions.create("transform"),
              transform: expanded ? "rotate(90deg)" : "none",
              "@media (prefers-reduced-motion: reduce)": {
                transition: "none",
              },
            }}
          />
        </IconButton>
        <Box flex={1} minWidth={0}>
          <OverflowTooltip title={change.summary}>
            <Typography
              noWrap
              sx={{
                typography: "s1",
                // Rejected: still listed until the save, so it can come back.
                ...(rejected && {
                  color: "text.tertiary",
                  textDecoration: "line-through",
                }),
              }}
            >
              {change.summary}
            </Typography>
          </OverflowTooltip>
          <OverflowTooltip title={sourceText(source)}>
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.tertiary" }}
            >
              {sourceText(source)}
            </Typography>
          </OverflowTooltip>
        </Box>
        <Button
          size="small"
          color="inherit"
          onClick={() => onOpen(link)}
          sx={{
            flexShrink: 0,
            maxWidth: LINK_MAX_WIDTH,
            color: "text.secondary",
            whiteSpace: "nowrap",
          }}
        >
          <OverflowTooltip title={linkText(link)}>
            <Box
              component="span"
              sx={{ overflow: "hidden", textOverflow: "ellipsis" }}
            >
              {linkText(link)}
            </Box>
          </OverflowTooltip>
        </Button>
        {canEdit && (
          <ChangeDecision
            decision={change.decision}
            disabled={disabled}
            rejectReason={
              heldFromReject ? COPY.rejectBlocked(heldFromReject.by) : null
            }
            restoreReason={
              heldFromRestore ? COPY.restoreBlocked(heldFromRestore.by) : null
            }
            onDecide={onDecide}
          />
        )}
      </Stack>
      <Collapse
        in={expanded}
        timeout={reduceMotion ? 0 : undefined}
        unmountOnExit
      >
        <Stack spacing={0.25} sx={{ px: 1.5, pb: 1.25, pl: 5.5 }}>
          {lines.slice(0, DIFF_LINES_SHOWN).map((line, index) => (
            // eslint-disable-next-line react/no-array-index-key
            <DiffLine key={index} line={line} />
          ))}
          {lines.length > DIFF_LINES_SHOWN && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {COPY.andMore(lines.length - DIFF_LINES_SHOWN)}
            </Typography>
          )}
        </Stack>
      </Collapse>
    </Box>
  );
}

ChangeRow.propTypes = {
  change: PropTypes.object.isRequired,
  // Every change in the review, to see which kept one needs this.
  changes: PropTypes.arrayOf(PropTypes.object).isRequired,
  canEdit: PropTypes.bool,
  disabled: PropTypes.bool,
  // (decision or null): decide this change, or clear its decision.
  onDecide: PropTypes.func,
  // (source link): go to where the change came from.
  onOpen: PropTypes.func,
};
