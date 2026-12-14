import PropTypes from "prop-types";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useEffect, useRef } from "react";
import {
  Box,
  Fade,
  IconButton,
  Stack,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { REVIEW_COPY } from "./designReview.constants";

function LineAction({ icon, label, onClick, disabled = false, hint = null }) {
  return (
    <Tooltip arrow title={hint || label}>
      <span>
        <IconButton
          size="small"
          aria-label={label}
          onClick={onClick}
          disabled={disabled || Boolean(hint)}
          sx={{
            p: 0.375,
            color: "text.tertiary",
            "&:hover": { color: "text.primary" },
          }}
        >
          <Iconify icon={icon} width={12} />
        </IconButton>
      </span>
    </Tooltip>
  );
}

LineAction.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  hint: PropTypes.string,
};

export function LineActions({
  onEdit,
  onRemove,
  editLabel = REVIEW_COPY.edit,
  removeLabel = REVIEW_COPY.remove,
  removeBlocked = null,
  disabled = false,
}) {
  if (!onEdit && !onRemove) return null;
  return (
    <Stack direction="row" sx={{ flexShrink: 0, ml: 1 }}>
      {onEdit && (
        <LineAction
          icon="solar:pen-linear"
          label={editLabel}
          onClick={onEdit}
          disabled={disabled}
        />
      )}
      {onRemove && (
        <LineAction
          icon="solar:trash-bin-minimalistic-linear"
          label={removeLabel}
          onClick={onRemove}
          disabled={disabled}
          hint={removeBlocked}
        />
      )}
    </Stack>
  );
}

LineActions.propTypes = {
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
  editLabel: PropTypes.string,
  removeLabel: PropTypes.string,
  removeBlocked: PropTypes.string,
  disabled: PropTypes.bool,
};

// Fades a swap between kept and removed, not the first paint. The caller keeps
// one key for both, so the swap re-runs this and not a fresh mount.
export function SwapFade({ removed, children }) {
  const reduce = useMediaQuery("(prefers-reduced-motion: reduce)");
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
  }, []);
  return (
    <Fade
      key={removed ? "removed" : "kept"}
      in
      appear={mounted.current}
      timeout={reduce ? 0 : undefined}
    >
      {children}
    </Fade>
  );
}

SwapFade.propTypes = {
  removed: PropTypes.bool,
  children: PropTypes.element.isRequired,
};

export default function ReviewLine({
  children,
  source = null,
  empty = false,
  onEdit,
  onRemove,
  editLabel = REVIEW_COPY.edit,
  removeLabel = REVIEW_COPY.remove,
  removeBlocked = null,
  disabled = false,
  action = null,
  wrap = false,
  removed = false,
}) {
  const whole = empty || wrap;
  return (
    <SwapFade removed={removed}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.5}
        sx={{
          px: 1.5,
          py: wrap ? 0.75 : 0,
          minHeight: 36,
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <OverflowTooltip title={whole ? "" : children}>
          <Typography
            component="div"
            noWrap={!whole}
            sx={{
              typography: "s1",
              color: empty
                ? "text.tertiary"
                : removed
                  ? "text.secondary"
                  : "text.primary",
              flex: "0 1 auto",
              minWidth: 0,
            }}
          >
            {children}
          </Typography>
        </OverflowTooltip>
        <Box sx={{ flex: 1 }} />
        {source && (
          <OverflowTooltip title={source}>
            <Typography
              noWrap
              sx={{
                typography: "s3",
                color: "text.tertiary",
                flexShrink: 0,
                pl: 1.5,
              }}
            >
              {source}
            </Typography>
          </OverflowTooltip>
        )}
        {action && <Box sx={{ flexShrink: 0, ml: 1 }}>{action}</Box>}
        <LineActions
          onEdit={onEdit}
          onRemove={onRemove}
          editLabel={editLabel}
          removeLabel={removeLabel}
          removeBlocked={removeBlocked}
          disabled={disabled}
        />
      </Stack>
    </SwapFade>
  );
}

ReviewLine.propTypes = {
  children: PropTypes.node,
  source: PropTypes.string,
  empty: PropTypes.bool,
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
  removeLabel: PropTypes.string,
  removeBlocked: PropTypes.string,
  disabled: PropTypes.bool,
  action: PropTypes.node,
  editLabel: PropTypes.string,
  // A sentence: show all of it on as many lines as it takes.
  wrap: PropTypes.bool,
  removed: PropTypes.bool,
};
