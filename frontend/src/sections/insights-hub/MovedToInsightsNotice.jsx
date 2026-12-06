import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Link } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import { useAuthContext } from "src/auth/hooks";
import { useInsightsHubEnabled } from "./insightsHubFlag";
import { HUB_TABS, hubPath } from "./insightsHubLinks";

// A small notice on the old Observe Insights and Ask pages while both places
// exist: the page is moving to the Insights hub. Shown only when the
// insightsHub flag is on. Dismissal is remembered per user and per page.

const COPY = {
  [HUB_TABS.REPORTS]: {
    message: "Insights reports are moving to the Insights page.",
    target: "Reports in Insights",
  },
  [HUB_TABS.ASK]: {
    message: "Ask is moving to the Insights page.",
    target: "Ask in Insights",
  },
};

// Old Observe page segment -> the hub tab its notice points to.
export const NOTICE_TAB_BY_SEGMENT = {
  insights: HUB_TABS.REPORTS,
  ask: HUB_TABS.ASK,
};

export function OldPageMovedNotice({ segment, projectId }) {
  const tab = NOTICE_TAB_BY_SEGMENT[segment];
  if (!tab) return null;
  return <MovedToInsightsNotice tab={tab} projectId={projectId} />;
}

OldPageMovedNotice.propTypes = {
  segment: PropTypes.string,
  projectId: PropTypes.string.isRequired,
};

export const movedNoticeKey = (tab, userId) =>
  `insights-moved-notice:${tab}:${userId ?? "anonymous"}`;

const readDismissed = (key) => {
  try {
    return globalThis.localStorage?.getItem(key) === "1";
  } catch {
    return false;
  }
};

export default function MovedToInsightsNotice({ tab, projectId }) {
  const enabled = useInsightsHubEnabled();
  const { user } = useAuthContext();
  const key = movedNoticeKey(tab, user?.id);
  const [dismissedKey, setDismissedKey] = useState(null);
  const copy = COPY[tab];

  if (!enabled || !copy) return null;
  if (dismissedKey === key || readDismissed(key)) return null;

  const dismiss = () => {
    try {
      globalThis.localStorage?.setItem(key, "1");
    } catch {
      // The notice stays hidden until the page reloads.
    }
    setDismissedKey(key);
  };

  return (
    <Box sx={{ px: 2, pt: 1, flexShrink: 0 }} data-moved-to-insights-notice>
      <Alert severity="info" onClose={dismiss}>
        {copy.message}{" "}
        <Link component={RouterLink} to={hubPath(projectId, tab)}>
          Open {copy.target}
        </Link>
      </Alert>
    </Box>
  );
}

MovedToInsightsNotice.propTypes = {
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  projectId: PropTypes.string.isRequired,
};
