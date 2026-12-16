import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  Collapse,
  IconButton,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { REVIEW_COPY as COPY } from "../workspace.constants";
import { rowText, sourceText } from "./sourceText";
import {
  diffLines,
  rejectBlock,
  restoreBlock,
  signOf,
  sourceLink,
  titleOf,
} from "./reviewView";

const DIFF_LINES_SHOWN = 12;
// A long file name gives way before the row's title does.
const LINK_MAX_WIDTH = 200;

const SIGN_COLOR = {
  "+": "status.success.fg",
  "−": "status.danger.fg",
  "~": "text.secondary",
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

/**
 * One unsaved change. Its checkbox says whether it goes in: ticked is included, unticked is rejected, and a rejected
 * one stays listed, struck through, to tick again until the save. Open in chat shows on hover or focus.
 */
export default function ChangeRow({
  change,
  changes,
  canEdit,
  disabled = false,
  showSource = true,
  onDecide,
  onOpen,
}) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [expanded, setExpanded] = useState(false);
  const title = titleOf(change);
  // An added item's line only repeats its title; a diff is worth opening when it says more than that.
  const lines = diffLines(change).filter(
    (line) => !(line.sign === "+" && !line.before && line.text === title),
  );
  const source = change.sources?.[0];
  const heldFromReject = rejectBlock(change, changes);
  const heldFromRestore = restoreBlock(change, changes);
  const rejected = change.decision === "rejected";
  const link = sourceLink(source);
  // Why this one can't change now: a kept change needs it, or it needs one that is out.
  const held = rejected
    ? heldFromRestore && COPY.restoreBlocked(heldFromRestore.by)
    : heldFromReject && COPY.rejectBlocked(heldFromReject.by);
  return (
    <Box
      data-testid={`change-${change.id}`}
      sx={{ "& + &": { borderTop: "1px solid", borderColor: "divider" } }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 1.5,
          minHeight: showSource ? 44 : 38,
          py: 0.5,
          // Quiet until reached for: Open in chat shows on hover or focus.
          "& .row-hover": { opacity: 0 },
          "&:hover .row-hover, &:focus-within .row-hover": { opacity: 1 },
          "@media (hover: none)": { "& .row-hover": { opacity: 1 } },
        }}
      >
        <CustomTooltip
          show={Boolean(held)}
          size="small"
          arrow
          title={held || ""}
        >
          <span>
            <Checkbox
              size="small"
              checked={!rejected}
              disabled={!canEdit || disabled}
              onChange={() =>
                !held && !disabled && onDecide(rejected ? "accepted" : "rejected")
              }
              inputProps={{
                "aria-label": COPY.includeChange(change.summary),
                "aria-disabled": held ? true : undefined,
              }}
              sx={{ p: 0.5, ml: -0.75, flexShrink: 0, opacity: held ? 0.5 : 1 }}
            />
          </span>
        </CustomTooltip>
        {signOf(change) !== "+" && (
          <Typography
            aria-hidden
            sx={{
              typography: "code_sm",
              fontWeight: 600,
              width: 10,
              flexShrink: 0,
              color: rejected ? "text.disabled" : SIGN_COLOR[signOf(change)],
            }}
          >
            {signOf(change)}
          </Typography>
        )}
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
              {title}
            </Typography>
          </OverflowTooltip>
          {showSource && (
            <OverflowTooltip title={sourceText(source)}>
              <Typography
                noWrap
                sx={{ typography: "s3", color: "text.tertiary" }}
              >
                {sourceText(source)}
              </Typography>
            </OverflowTooltip>
          )}
        </Box>
        <Button
          className="row-hover"
          variant="outlined"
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
        {lines.length > 0 && (
          <IconButton
            size="small"
            aria-label={expanded ? COPY.hideChange : COPY.showChange}
            aria-expanded={expanded}
            onClick={() => setExpanded((open) => !open)}
            sx={{ flexShrink: 0, mr: -0.5 }}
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
        )}
      </Stack>
      <Collapse
        in={expanded}
        timeout={reduceMotion ? 0 : undefined}
        unmountOnExit
      >
        <Stack spacing={0.25} sx={{ px: 1.5, pb: 1.25, pl: 10 }}>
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
  // False where the whole group shares one source, shown once on its heading.
  showSource: PropTypes.bool,
  // ("accepted" | "rejected"): include this change, or leave it out.
  onDecide: PropTypes.func,
  // (source link): go to where the change came from.
  onOpen: PropTypes.func,
};
