import { useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";

import { SavedButNotAppliedError } from "../../providers/hooks/useGatewayConfig";
import { apiErrorMessage } from "../api";
import { isMCPEnabled } from "../utils";
import { useMCPConfigPatch } from "./useMCPConfigPatch";
import { confirmedTurnOn } from "../turnOnToast";

/** Shared organization MCP turn-on and turn-off state and handlers. */
export function useMCPToggleActions({
  gatewayId,
  canEdit,
  mcpOff,
  statusError,
  mcpStatus,
  mcpConfig,
  verdict,
  refetchConfig,
  refetchStatus,
}) {
  const patch = useMCPConfigPatch(gatewayId);
  const canTurnOff =
    canEdit &&
    Boolean(gatewayId) &&
    !mcpOff &&
    !statusError &&
    mcpStatus !== undefined &&
    (verdict.kind === "on" || verdict.kind === "empty") &&
    (mcpConfig?.enabled === true || isMCPEnabled(mcpStatus));

  const [turnOffOpen, setTurnOffOpen] = useState(false);
  const [turnOffError, setTurnOffError] = useState(null);
  const turnOffShown = turnOffOpen && canTurnOff;

  // A save answers after the render that sent it, so its error handler reads
  // here whether the question is still on screen.
  const turnOffShownRef = useRef(turnOffShown);
  useEffect(() => {
    turnOffShownRef.current = turnOffShown;
  }, [turnOffShown]);

  // The question closes when MCP stops reading as on (for example a status
  // read fails), so it never opens again by itself when the status recovers.
  useEffect(() => {
    if (canTurnOff) return;
    setTurnOffOpen(false);
    setTurnOffError(null);
  }, [canTurnOff]);

  const turnOn = () => {
    if (!canEdit || mcpOff || patch.isPending || !gatewayId) return;
    patch.mutate(
      { enabled: true },
      {
        onSuccess: async (result) => {
          if (result?.gateway_synced === false) {
            enqueueSnackbar(new SavedButNotAppliedError(result).message, {
              variant: "warning",
            });
          } else {
            // What the re-read configuration and status confirm.
            const { message, variant } = await confirmedTurnOn({
              refetchConfig,
              refetchStatus,
            });
            enqueueSnackbar(message, { variant });
          }
        },
        onError: (err) =>
          enqueueSnackbar(apiErrorMessage(err, "MCP could not be turned on."), {
            variant: "error",
          }),
      },
    );
  };

  const openTurnOff = () => {
    setTurnOffError(null);
    setTurnOffOpen(true);
  };

  const closeTurnOff = () => {
    setTurnOffOpen(false);
  };

  // The same write as turnOn, with the off value. Nothing changes on the
  // page until it lands; a failure stays in the dialog, and MCP stays on. If
  // the dialog closed while the save was pending, the failure shows as an
  // error toast, as Turn on MCP's does.
  const turnOff = () => {
    if (!canTurnOff || patch.isPending) return;
    setTurnOffError(null);
    patch.mutate(
      { enabled: false },
      {
        onSuccess: (result) => {
          setTurnOffOpen(false);
          if (result?.gateway_synced === false) {
            enqueueSnackbar(new SavedButNotAppliedError(result).message, {
              variant: "warning",
            });
          } else {
            enqueueSnackbar("MCP turned off for this organization", {
              variant: "success",
            });
          }
        },
        onError: (err) => {
          const message = apiErrorMessage(err, "MCP could not be turned off.");
          if (turnOffShownRef.current) setTurnOffError(message);
          else enqueueSnackbar(message, { variant: "error" });
        },
      },
    );
  };

  return {
    canTurnOff,
    isPending: patch.isPending,
    turnOffShown,
    turnOffError,
    openTurnOff,
    closeTurnOff,
    turnOn,
    turnOff,
  };
}
