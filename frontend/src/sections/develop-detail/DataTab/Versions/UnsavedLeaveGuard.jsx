import React, { useContext, useEffect, useRef, useState } from "react";
import {
  UNSAFE_NavigationContext as NavigationContext,
  parsePath,
  useLocation,
  useParams,
} from "react-router-dom";
import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";
import { useBeforeUnload } from "src/hooks/useBeforeUnload";
import { useChangeSet } from "./changeSetStore";
import { discardLossText, pendingTotal } from "./versionText";

const pathOf = (to) => (typeof to === "string" ? parsePath(to) : to).pathname;

/**
 * Leave guard for staged dataset edits (the pending-changes bar's edits live
 * only in memory). While edits are staged:
 *  - a reload or tab close gets the browser's own leave-page confirmation;
 *  - an in-app move to another page (the app uses a BrowserRouter, which has
 *    no useBlocker) is held and the app's confirm dialog asks first. A change
 *    of search params on the same page (tabs, panels) is never held.
 * Confirming leaves and drops the staged edits; Stay keeps both. Nothing is
 * asked when no edits are staged; the guards end when they are saved or
 * discarded.
 */
const UnsavedLeaveGuard = () => {
  const { dataset: datasetId } = useParams();
  const cs = useChangeSet(datasetId);
  const { navigator } = useContext(NavigationContext);
  const { pathname } = useLocation();
  const [held, setHeld] = useState(null);
  const pathRef = useRef(pathname);
  pathRef.current = pathname;
  const { hasPending } = cs;

  useBeforeUnload(hasPending);

  useEffect(() => {
    if (!hasPending || !navigator) return undefined;
    const { push, replace } = navigator;
    const wrap = (orig) =>
      function guarded(to, ...rest) {
        if (pathOf(to) === pathRef.current) return orig.call(this, to, ...rest);
        setHeld(() => () => orig.call(navigator, to, ...rest));
        return undefined;
      };
    const guardedPush = wrap(push);
    const guardedReplace = wrap(replace);
    navigator.push = guardedPush;
    navigator.replace = guardedReplace;
    return () => {
      if (navigator.push === guardedPush) navigator.push = push;
      if (navigator.replace === guardedReplace) navigator.replace = replace;
    };
  }, [hasPending, navigator]);

  useEffect(() => {
    if (!hasPending) setHeld(null);
  }, [hasPending]);

  const total = pendingTotal(cs.counts);
  return (
    <ConfirmDialog
      open={Boolean(held) && hasPending}
      onClose={() => setHeld(null)}
      title={`Leave with ${total} unsaved change${total === 1 ? "" : "s"}?`}
      body={discardLossText(cs.counts)}
      irreversible
      cancelLabel="Stay"
      confirmLabel="Leave and discard"
      onConfirm={() => {
        const go = held;
        setHeld(null);
        cs.discard();
        go?.();
      }}
    />
  );
};

export default UnsavedLeaveGuard;
