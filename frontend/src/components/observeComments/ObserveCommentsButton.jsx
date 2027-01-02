import React, { useState } from "react";
import PropTypes from "prop-types";
import { Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { useObserveCommentCounts } from "src/api/project/observe-comments";
import ObserveCommentsDrawer from "./ObserveCommentsDrawer";

/**
 * The comment count on a trace, span or session; opens its thread in a side
 * panel. Renders nothing without a project and a target.
 */
const ObserveCommentsButton = ({
  projectId,
  targetType,
  targetId,
  sx,
  counts: asks = true,
  hideZero = false,
}) => {
  const [open, setOpen] = useState(false);
  const { data: counts } = useObserveCommentCounts(
    projectId,
    targetType,
    [targetId],
    { enabled: asks },
  );
  if (!projectId || !targetId) return null;
  const count = Number(counts?.[targetId] ?? 0);
  const label =
    count === 1 ? "1 comment" : count ? `${count} comments` : "Comments";
  const bare = hideZero && !count;

  return (
    <>
      <Tooltip title={count ? label : "Add a comment"} arrow placement="bottom">
        <Button
          size="small"
          color="inherit"
          aria-label={label}
          data-testid={`observe-comments-button-${targetType}`}
          onClick={() => setOpen(true)}
          startIcon={<Iconify icon="solar:chat-round-line-linear" width={14} />}
          sx={{
            minWidth: 0,
            ...sx,
            // Alone the icon stands in the middle.
            ...(bare && { px: 0, "& .MuiButton-startIcon": { m: 0 } }),
          }}
        >
          {bare ? null : count}
        </Button>
      </Tooltip>
      {open && (
        <ObserveCommentsDrawer
          open={open}
          onClose={() => setOpen(false)}
          projectId={projectId}
          targetType={targetType}
          targetId={targetId}
        />
      )}
    </>
  );
};

ObserveCommentsButton.propTypes = {
  projectId: PropTypes.string,
  targetType: PropTypes.oneOf(["span", "trace", "session"]).isRequired,
  targetId: PropTypes.string,
  sx: PropTypes.object,
  // Whether the count may be asked for yet: what the button stands beside can
  // be more urgent.
  counts: PropTypes.bool,
  // Without a comment only the icon stands there.
  hideZero: PropTypes.bool,
};

export default ObserveCommentsButton;
