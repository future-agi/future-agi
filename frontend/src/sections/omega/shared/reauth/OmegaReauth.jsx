import React, {
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Typography from "@mui/material/Typography";
import { useQueryClient } from "@tanstack/react-query";

import { ClosableDialog } from "src/components/custom-dialog";
import {
  REAUTH_WAY,
  useConsoleReauth,
} from "src/sections/omega/console/use-console-reauth";

import { confirm, current, subscribe } from "../reauthSignal";
import ReauthButtons from "./ReauthButtons";
import { ReauthContext } from "./reauthContext";
import { REAUTH_COPY, REAUTH_PROMPT } from "./reauthCopy";

/** What the tabs read through Omega; everything else on the page is untouched. */
const OMEGA_READS = new Set([
  "omega-deployments",
  "omega-sandboxes",
  "omega-agents",
]);

/**
 * One for each page of the tabs, around all of it. While Omega wants a recent
 * check that it's this person, it holds the way to confirm: ReauthNotice shows
 * it above the page, useReauthNote beside a form, the gates in their panel.
 *
 * A page or a poll that was refused never interrupts. A refused write does,
 * once: the person pressed something, and the strip can be behind a drawer.
 * After Cancel only the buttons ask again.
 *
 * However it ends (here, in another tab, by a poll that was accepted), the page
 * reads its data again. Nothing that was to change something is ever sent again
 * from here: the person presses again.
 */
export default function OmegaReauth({ children }) {
  const queryClient = useQueryClient();
  const { needed, refusedWrites } = useSyncExternalStore(
    subscribe,
    current,
    current,
  );
  const [confirmed, setConfirmed] = useState(0);
  const [isInfoOpen, setInfoOpen] = useState(false);
  const openedItself = useRef(false);
  const wasNeeded = useRef(false);
  const { way, copy, action, secondaryAction, signIn, dialog } =
    useConsoleReauth({
      needed,
      // It opens itself only as said above, never because something was read.
      open: false,
      copy: REAUTH_COPY,
      prompt: REAUTH_PROMPT,
      onConfirmed: confirm,
    });

  const latest = useRef(null);
  latest.current = { action, isPrompting: Boolean(dialog) };
  useEffect(() => {
    if (!needed || refusedWrites === 0 || !way || openedItself.current) return;
    openedItself.current = true;
    if (latest.current.isPrompting) return;
    if (way === REAUTH_WAY.PROMPT) latest.current.action.onClick();
    else setInfoOpen(true);
  }, [needed, refusedWrites, way]);

  useEffect(() => {
    if (needed) {
      wasNeeded.current = true;
      return;
    }
    if (!wasNeeded.current) return;
    wasNeeded.current = false;
    openedItself.current = false;
    setInfoOpen(false);
    setConfirmed((times) => times + 1);
    queryClient.invalidateQueries({
      predicate: ({ queryKey }) => OMEGA_READS.has(queryKey[0]),
    });
  }, [needed, queryClient]);

  // The hook makes these anew at each render; the readers need them once.
  const ways = useRef(null);
  ways.current = { action, secondaryAction, signIn };
  const actionLabel = action.label;
  const isLeaving = action.disabled;
  const secondLabel = secondaryAction?.label ?? null;
  const value = useMemo(
    () => ({
      needed,
      confirmed,
      copy,
      action: {
        label: actionLabel,
        disabled: isLeaving,
        onClick: () => ways.current.action.onClick(),
      },
      secondaryAction: secondLabel
        ? {
            label: secondLabel,
            disabled: isLeaving,
            onClick: () => ways.current.secondaryAction?.onClick(),
          }
        : null,
      signIn: () => ways.current.signIn(),
    }),
    [needed, confirmed, copy, actionLabel, secondLabel, isLeaving],
  );

  const closeInfo = () => setInfoOpen(false);
  // The second button of a social session opens the prompt in place of this.
  const infoSecondary =
    way === REAUTH_WAY.SOCIAL && value.secondaryAction
      ? {
          ...value.secondaryAction,
          onClick: () => {
            closeInfo();
            value.secondaryAction.onClick();
          },
        }
      : value.secondaryAction;
  return (
    <ReauthContext.Provider value={value}>
      {children}
      {dialog}
      {needed && isInfoOpen && way !== REAUTH_WAY.PROMPT && (
        <ClosableDialog
          open
          // The provider is opening: closing this would not stop it.
          onClose={isLeaving ? undefined : closeInfo}
          maxWidth="xs"
          fullWidth
          data-testid="omega-reauth-info"
        >
          <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
            {copy.title}
          </DialogTitle>
          <DialogContent>
            <Typography variant="s1" color="text.secondary">
              {copy.notice}
            </Typography>
          </DialogContent>
          <DialogActions sx={{ px: 3, pb: 2, flexWrap: "wrap", gap: 1 }}>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={isLeaving}
              onClick={closeInfo}
            >
              Cancel
            </Button>
            <ReauthButtons
              action={value.action}
              secondaryAction={infoSecondary}
              testId="omega-reauth-info"
            />
          </DialogActions>
        </ClosableDialog>
      )}
    </ReauthContext.Provider>
  );
}

OmegaReauth.propTypes = { children: PropTypes.node };
