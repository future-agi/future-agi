import React, { useEffect, useState } from "react";
import { FormControlLabel, Switch, Tooltip, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { setStorage } from "src/hooks/use-local-storage";
import {
  AUTO_REFRESH_KEY,
  isObserveAutoRefreshOn,
} from "src/sections/topics/explore/useTopicsRefetchInterval";

/**
 * The hub's own "Auto refresh (10s)" switch: the same setting as Observe's
 * header (one `autoRefresh` in local storage), so Topics' counts update
 * every 10 seconds while it is on, here and on Observe. Turning it on or off
 * says so in a toast.
 */
export default function HubAutoRefresh() {
  const [on, setOn] = useState(isObserveAutoRefreshOn);
  // A change made on an Observe page (this tab or another) shows here too.
  useEffect(() => {
    const sync = () => setOn(isObserveAutoRefreshOn());
    window.addEventListener("storage", sync);
    window.addEventListener("focus", sync);
    return () => {
      window.removeEventListener("storage", sync);
      window.removeEventListener("focus", sync);
    };
  }, []);
  const toggle = () => {
    const next = !on;
    setStorage(AUTO_REFRESH_KEY, next);
    setOn(next);
    // This tab's Topics queries read the setting on a storage event, which
    // a write in the same tab doesn't send.
    window.dispatchEvent(
      new StorageEvent("storage", { key: AUTO_REFRESH_KEY }),
    );
    // Both ways, as the design says it.
    enqueueSnackbar(
      next
        ? "Auto refresh on. Topic counts update every 10 seconds."
        : "Auto refresh off",
      { variant: "info" },
    );
  };
  return (
    <Tooltip
      arrow
      describeChild
      title={
        on
          ? "Turn off to refresh by hand"
          : "Updates the Topics numbers every 10 seconds"
      }
    >
      <FormControlLabel
        sx={{ mr: 0, ml: 0, gap: 0.5 }}
        control={
          <Switch
            size="small"
            checked={on}
            onChange={toggle}
            // A switch, read as one: on or off.
            inputProps={{ role: "switch", "aria-checked": on }}
          />
        }
        label={
          <Typography variant="s1" sx={{ whiteSpace: "nowrap" }}>
            Auto refresh (10s)
          </Typography>
        }
      />
    </Tooltip>
  );
}
