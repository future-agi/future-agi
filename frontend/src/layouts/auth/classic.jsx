import React from "react";
import PropTypes from "prop-types";
import {
  Events,
  getPageViewEvent,
  pageViewPath,
  trackEvent,
} from "src/utils/Mixpanel";
import { useLocation } from "react-router-dom";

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

  // The Signal screens draw their own full-screen layout; this wrapper only
  // keeps the page-view tracking. `display: contents` leaves the layout untouched.
  return <div style={{ display: "contents" }}>{children}</div>;
}

AuthClassicLayout.propTypes = {
  children: PropTypes.node,
};
