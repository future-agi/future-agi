import PropTypes from "prop-types";
import { createPortal } from "react-dom";
import { useInsightsHub } from "./hubContext";

// The tab owns its controls and their state. With limited space, keep them
// beside the content instead of crowding the project picker or tab list.
export default function HubActionSlot({ name, children }) {
  const target = useInsightsHub()?.[name];
  return target ? createPortal(children, target) : children;
}

HubActionSlot.propTypes = {
  name: PropTypes.oneOf(["scopeActions", "sourceActions"]).isRequired,
  children: PropTypes.node,
};
