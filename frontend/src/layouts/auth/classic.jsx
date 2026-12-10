import React from "react";
import PropTypes from "prop-types";
import {
  Events,
  getPageViewEvent,
  pageViewPath,
  trackEvent,
} from "src/utils/Mixpanel";
import { useLocation } from "react-router-dom";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";

// ----------------------------------------------------------------------

export default function AuthClassicLayout({ children }) {
  const location = useLocation();

  React.useEffect(() => {
    const { eventName, extras = {} } = getPageViewEvent(location.pathname) || {
      eventName: Events.pageView,
      extras: {},
    };
    trackEvent(eventName, { path: pageViewPath(location.pathname), ...extras });
  }, [location]);

  // The Signal screens draw their own full-screen layout; this wrapper keeps
  // the page-view tracking and puts every auth page under the session-replay
  // text mask. `display: contents` leaves the layout untouched.
  return (
    <div className={AUTH_REPLAY_MASK_CLASS} style={{ display: "contents" }}>
      {children}
    </div>
  );
}

AuthClassicLayout.propTypes = {
  children: PropTypes.node,
};
