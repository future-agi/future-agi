import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Box, Button, Tooltip } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import { closeSnackbar, enqueueSnackbar } from "src/components/snackbar";
import { paths } from "src/routes/paths";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import {
  formatWhen,
  saveExplanation,
  unsaveExplanation,
  whyKeys,
} from "./whyApi";
import { whyListKeys } from "./whyList";

// Save: keeps a completed explanation in What changed this week, past the
// newest ones, with a Saved mark on its card. Clicking "Saved" stops
// keeping it there. Saving changes nothing in the explanation itself. The
// toast after a save has "Open", which goes to that list.

export const SAVE_TIP = "Keep in What changed this week";
// Once saved, the tooltip says what a click does now.
export const SAVED_TIP = "Saved in What changed this week. Click to remove it.";
export const VIEWER_CANT_SAVE = "Viewers can read this but can't save it.";

/** The toast once saved: where it went, and when its numbers are from. */
export function savedToast(explanation) {
  const asOf = formatWhen(explanation?.snapshot_at);
  return asOf
    ? `Saved to What changed this week. Numbers as of ${asOf}.`
    : "Saved to What changed this week.";
}

export default function SaveExplanationButton({
  explanation,
  projectId,
  onChanged,
}) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const canSave = useCanStartRuns();
  const [busy, setBusy] = useState(false);
  // What this page last made it, until the read says so too.
  const [savedHere, setSavedHere] = useState(null);
  const savedAt = explanation?.saved_at ?? null;
  useEffect(() => setSavedHere(null), [savedAt]);
  const saved = savedHere ?? Boolean(savedAt);
  // False once the user has moved on from this explanation.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const toggle = async () => {
    if (busy) return;
    const action = saved ? "unsave" : "save";
    // Ids and fixed words only, as the page's other actions.
    trackEvent(Events.whyActionClicked, {
      project_id: projectId ?? null,
      explanation_id: explanation?.id ?? null,
      action,
      verdict_kind: explanation?.result?.verdict?.kind ?? null,
    });
    setBusy(true);
    try {
      if (saved) await unsaveExplanation(explanation.id);
      else await saveExplanation(explanation.id);
      queryClient.invalidateQueries({ queryKey: whyListKeys.list(projectId) });
      if (!mountedRef.current) {
        // The page has moved on: this explanation is read again when it
        // comes back to it, and nothing is said over the next one.
        queryClient.invalidateQueries({
          queryKey: whyKeys.explanation(explanation.id),
        });
        return;
      }
      onChanged?.();
      setSavedHere(!saved);
      if (saved) {
        enqueueSnackbar("Removed from What changed this week.", {
          variant: "success",
        });
        return;
      }
      const list = projectId
        ? paths.dashboard.insightsHub.whyList(projectId)
        : null;
      enqueueSnackbar(savedToast(explanation), {
        variant: "success",
        // "Open" goes to where it was kept.
        ...(list
          ? {
              action: (key) => (
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => {
                    closeSnackbar(key);
                    navigate(list);
                  }}
                >
                  Open
                </Button>
              ),
            }
          : {}),
      });
    } catch (err) {
      if (!mountedRef.current) return;
      enqueueSnackbar(
        actionErrorMessage(err, {
          fallback: saved
            ? "Couldn't remove this explanation."
            : "Couldn't save this explanation.",
        }),
        { variant: "error" },
      );
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const icon = saved ? "solar:check-circle-linear" : "solar:diskette-linear";
  // A Viewer's reason first: they can't click it either way.
  let tip = VIEWER_CANT_SAVE;
  if (canSave) tip = saved ? SAVED_TIP : SAVE_TIP;
  return (
    <Tooltip title={tip} describeChild>
      {/* Focusable, so the reason shows from the keyboard too. */}
      <Box component="span" tabIndex={canSave ? undefined : 0}>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={!canSave || busy}
          aria-pressed={saved}
          data-testid="why-save"
          startIcon={<Iconify icon={icon} width={16} />}
          onClick={toggle}
        >
          {saved ? "Saved" : "Save"}
        </Button>
      </Box>
    </Tooltip>
  );
}

SaveExplanationButton.propTypes = {
  /** The completed explanation: its id, `saved_at` and `snapshot_at`. */
  explanation: PropTypes.object.isRequired,
  /** The project whose list of changes it is kept in. */
  projectId: PropTypes.string,
  /** Called once it is saved or unsaved, so the page reads it again. */
  onChanged: PropTypes.func,
};
