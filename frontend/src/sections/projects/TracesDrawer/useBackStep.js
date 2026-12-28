import { useEffect, useRef } from "react";
import { useLocation, useNavigate, useNavigationType } from "react-router-dom";

// What opens over a page is closed with Back on a phone, and nothing else is.
// As a conversation opened from its topic does, it adds a step to the history
// of the page, at the same address, and closing it takes that step back.

let count = 0;

/** Goes back over the step the page stands on. What was written into the
 * address meanwhile, as by a filter of the list beside it, is put into the
 * entry below before the page reads it, or closing would undo it. */
function takeBack(navigate) {
  const { pathname, search, hash } = window.location;
  const carry = () =>
    window.history.replaceState(
      window.history.state,
      "",
      `${pathname}${search}${hash}`,
    );
  window.addEventListener("popstate", carry, { capture: true, once: true });
  navigate(-1);
}

/**
 * For a page something opens over with a step of this `name`: a page that is
 * loaded again, or come back to, on such a step has nothing open. The step is
 * gone over at once, or the first Back would do nothing one can see.
 */
export function useStepLeft(name) {
  const location = useLocation();
  const navigate = useNavigate();
  const arriving = useRef(true);
  const passed = useRef(null);
  useEffect(() => {
    if (!arriving.current || passed.current === location.key) return;
    if (!location.state?.[name]) {
      arriving.current = false;
      return;
    }
    passed.current = location.key;
    takeBack(navigate);
  }, [location, name, navigate]);
}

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
    if (step && at.current.state?.[name] === step.id) takeBack(navigate);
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
