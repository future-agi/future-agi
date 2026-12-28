import { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate, useNavigationType } from "react-router-dom";

// The session screen covers a phone, where Back is how one closes it. A dot
// read from the map adds a step to the history, as a conversation opened from
// a topic does (`open` of LiveTopicDetail): another dot takes its place,
// closing takes it back, and Forward opens it again. The address stays the
// map's own, and the step itself says which dot of which map it is.

/** `id`: the dot that is read, or null. `map` tells the maps of a page apart.
 * `onOpen(id)` and `onClose()` follow the browser's Back and Forward. */
export default function MapBack({ map, id, onOpen, onClose }) {
  const navigate = useNavigate();
  const location = useLocation();
  const isBrowser = useNavigationType() === "POP";
  const dot = location.state?.dot;
  const step = dot?.map === map ? dot.id : null;
  const was = useRef(null);
  useEffect(() => {
    if (id === was.current) return;
    was.current = id;
    if (id && id !== step) {
      const { pathname, search, hash, state } = location;
      navigate(
        { pathname, search, hash },
        { replace: Boolean(step), state: { ...state, dot: { map, id } } },
      );
    } else if (!id && step) navigate(-1);
    // Only when another dot is read, or none.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);
  useEffect(() => {
    // A filter or a grouping that changed the address closes nothing by it.
    if (!isBrowser || step === id) return;
    if (step) onOpen(step);
    else onClose();
    // Only when the browser went to another step.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step]);
  return null;
}

MapBack.propTypes = {
  map: PropTypes.string.isRequired,
  id: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};
