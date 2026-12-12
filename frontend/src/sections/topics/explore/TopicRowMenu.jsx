import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import Iconify from "src/components/iconify";
import { useCanStartRuns } from "src/sections/projects/runPermission";

// A topic row's ⋯ menu on the Topics overview. It sits beside the row's
// link, never inside it, so opening it never opens the topic. It shows on
// the row's hover or keyboard focus, and always where there is no hover.

export const ROW_MENU_CLASS = "topic-row-menu";

export default function TopicRowMenu({
  topic,
  busy,
  askDenied,
  onOpen,
  onExplain,
  onCheck,
  live = false,
  whyOn = true,
}) {
  const canWrite = useCanStartRuns();
  const [anchor, setAnchor] = useState(null);
  const close = () => setAnchor(null);
  const choose = (action) => () => {
    close();
    action(topic);
  };
  // Nothing to hand over from a topic with no sessions.
  const empty = !topic.sessions;
  // The surrounding row already opens the topic for read-only members.
  if (!canWrite) return null;
  return (
    <>
      <Tooltip title="More" arrow>
        <IconButton
          size="small"
          className={ROW_MENU_CLASS}
          aria-label={`${topic.name} actions`}
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{
            opacity: 0,
            "&:focus-visible, &[aria-expanded='true']": { opacity: 1 },
            "@media (hover: none)": { opacity: 1 },
          }}
        >
          <Iconify icon="solar:menu-dots-bold" width={18} />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem onClick={choose(onOpen)}>
          <ListItemIcon>
            <Iconify icon="solar:arrow-right-linear" width={16} />
          </ListItemIcon>
          <ListItemText>Open topic</ListItemText>
        </MenuItem>
        {whyOn && (
          <MenuItem disabled={busy || empty} onClick={choose(onExplain)}>
            <ListItemIcon>
              <Iconify icon="solar:document-text-linear" width={16} />
            </ListItemIcon>
            <ListItemText>
              {live ? "Explain change" : "Explain in Reports"}
            </ListItemText>
          </MenuItem>
        )}
        <MenuItem disabled={busy || empty} onClick={choose(onCheck)}>
          <ListItemIcon>
            <Iconify icon="solar:chat-round-line-linear" width={16} />
          </ListItemIcon>
          <ListItemText>
            {live ? "Fix plan" : "Check every session"}
          </ListItemText>
          {askDenied && <EnterpriseMark compact />}
        </MenuItem>
      </Menu>
    </>
  );
}

TopicRowMenu.propTypes = {
  live: PropTypes.bool,
  whyOn: PropTypes.bool,
  topic: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    sessions: PropTypes.number,
  }).isRequired,
  busy: PropTypes.bool,
  // Instant eval is Enterprise: Check every session is marked without it.
  askDenied: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onExplain: PropTypes.func.isRequired,
  onCheck: PropTypes.func.isRequired,
};
