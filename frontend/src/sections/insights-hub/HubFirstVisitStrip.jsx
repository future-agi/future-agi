import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Box, IconButton } from "@mui/material";
import { useLocation, useNavigationType } from "react-router-dom";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { useAuthContext } from "src/auth/hooks";

// A compact "How they fit together" for a viewer's first visit to the hub.
// It shows once per user in this browser, and only on the page where it
// first appeared: any navigation, or its ×, retires it. The ⓘ beside the
// title keeps the full version.

const SEEN_KEY = "insights-hub-strip-seen";
export const HUB_STRIP_HIDE_TIP =
  "Hide. The ⓘ next to Insights brings it back.";

const keyFor = (userId) => `${SEEN_KEY}:${userId}`;

// Per user, for this page load: the history entry the strip appeared on
// (its key and pathname) and whether it has retired. It outlives a remount
// of the frame, and stands in for storage when storage is blocked.
const pageLoad = new Map();

function seenBefore(userId) {
  try {
    return globalThis.localStorage?.getItem(keyFor(userId)) === "1";
  } catch {
    return false;
  }
}

function markSeen(userId) {
  try {
    globalThis.localStorage?.setItem(keyFor(userId), "1");
  } catch {
    // Storage is blocked or full: it shows once per page load instead.
  }
}

// Whether the strip shows for this user at this location. The first call
// for a user who has not seen it claims the history entry; the visit is
// stored once the strip has rendered. Moving to another entry retires it,
// even on the same pathname (a new report, Back). A page that settles its
// own URL in place (opening its latest report or run) replaces the entry
// on the same pathname, and the strip follows it.
function stripShows(userId, { pathname, key }, navigationType) {
  let entry = pageLoad.get(userId);
  if (!entry) {
    entry = seenBefore(userId)
      ? { pathname: null, key: null, gone: true }
      : { pathname, key, gone: false };
    pageLoad.set(userId, entry);
  }
  if (!entry.gone && entry.key !== key) {
    if (navigationType === "REPLACE" && entry.pathname === pathname) {
      entry.key = key;
    } else {
      entry.gone = true;
    }
  }
  // A location with no key still has its pathname.
  if (!entry.gone && entry.pathname !== pathname) entry.gone = true;
  return !entry.gone;
}

function retire(userId) {
  const entry = pageLoad.get(userId);
  if (entry) entry.gone = true;
}

/**
 * Retires the strip on the viewer's own action that keeps the page's
 * pathname (starting a run replaces ?new=1 with ?run=…): any navigation
 * retires it, and that is one, unlike a page settling its own URL. Call it
 * before navigating.
 */
export function retireHubFirstVisitStrip() {
  pageLoad.forEach((entry) => {
    entry.gone = true;
  });
}

/** Forgets this page load's state, as a reload does. For tests. */
export function resetHubFirstVisitStrip() {
  pageLoad.clear();
}

export default function HubFirstVisitStrip({ onHide, children }) {
  const { user } = useAuthContext();
  const userId = user?.id ? String(user.id) : null;
  const location = useLocation();
  const navigationType = useNavigationType();
  const [dismissed, setDismissed] = useState(false);
  // With no signed-in user there is no one to remember it for.
  const shown =
    Boolean(userId) &&
    !dismissed &&
    stripShows(userId, location, navigationType);

  useEffect(() => {
    if (shown) markSeen(userId);
  }, [shown, userId]);

  // Leaving the frame is a navigation too, so the strip does not come back
  // when the viewer returns to the page it first showed on.
  useEffect(
    () => () => {
      if (userId) retire(userId);
    },
    [userId],
  );

  if (!shown) return null;

  const hide = () => {
    retire(userId);
    // Focus moves to the way back before this button goes away.
    onHide?.();
    setDismissed(true);
  };

  return (
    <Box sx={{ px: { xs: 1.5, sm: 3 }, pb: 1.5, flexShrink: 0 }}>
      <Box
        role="note"
        aria-label="How Topics, Ask and Reports fit together"
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          p: 0.5,
          bgcolor: "background.neutral",
          borderRadius: 1,
        }}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>{children}</Box>
        <CustomTooltip
          show
          describeChild
          title={HUB_STRIP_HIDE_TIP}
          placement="bottom"
          arrow
          size="small"
          type="black"
        >
          <IconButton
            size="small"
            aria-label="Hide"
            onClick={hide}
            sx={{ color: "text.disabled" }}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </CustomTooltip>
      </Box>
    </Box>
  );
}

HubFirstVisitStrip.propTypes = {
  onHide: PropTypes.func,
  children: PropTypes.node.isRequired,
};
