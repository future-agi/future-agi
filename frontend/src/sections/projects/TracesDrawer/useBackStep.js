import { useEffect, useRef } from "react";
import { useLocation, useNavigate, useNavigationType } from "react-router-dom";

// What opens over a page is closed with Back on a phone, and nothing else is.
// As a conversation opened from its topic does, it adds a step to the history
// of the page, at the same address, and closing it takes that step back.

let count = 0;

/**
 * A step in the history for as long as `open` is true. `onBack` is called when
 * somebody went back over it; the function it answers takes the step back, for
 * an opener that is gone with what it closes. `name` tells one kind of step
 * from another: a trace that is open over a session keeps the session's.
 */
export default function useBackStep(name, open, onBack) {
  const location = useLocation();
  const type = useNavigationType();
  const navigate = useNavigate();
  const at = useRef(null);
  at.current = location;
  // The step: its id, and whether the page stood on it already.
  const mine = useRef(null);
  const back = useRef(onBack);
  back.current = onBack;

  const leave = () => {
    const step = mine.current;
    mine.current = null;
    // A page that went elsewhere meanwhile is left where it is.
    if (step && at.current.state?.[name] === step.id) navigate(-1);
  };
  const latest = useRef(leave);
  latest.current = leave;

  useEffect(() => {
    if (!open) {
      latest.current();
      return;
    }
    if (mine.current) return;
    const { pathname, search, hash, state } = at.current;
    // One that was left behind, as by a page that was loaded again, is taken.
    if (state?.[name]) {
      mine.current = { id: state[name], stood: true };
      return;
    }
    count += 1;
    mine.current = { id: `${name}-${Date.now()}-${count}`, stood: false };
    // Some of a page's state is written into the address beside the router.
    const isShown = window.location.pathname === pathname;
    navigate(
      { pathname, search: isShown ? window.location.search : search, hash },
      { state: { ...state, [name]: mine.current.id } },
    );
    // Only when it opens or closes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  useEffect(() => {
    const step = mine.current;
    if (!step) return;
    if (location.state?.[name] === step.id) step.stood = true;
    else if (type === "POP" && step.stood) {
      mine.current = null;
      back.current();
    }
  }, [location, type, name]);

  return leave;
}
