import { useMemo } from "react";
import { alpha, useTheme, type Theme } from "@mui/material/styles";

import { CALL_MARKER_KIND, LIVE_TURN_ROLE } from "../callPlayer.constants";

// The DS status roles the MUI palette type does not declare. Optional, so a
// theme without them (a bare test theme) falls back instead of throwing.
type DsPalette = Theme["palette"] & {
  status?: {
    discovery?: { solid?: string };
    info?: { fg?: string };
    danger?: { fg?: string };
    warning?: { solid?: string };
  };
};

export default function useCallColors() {
  const theme = useTheme();
  const { status } = theme.palette as DsPalette;
  const agentColor = status?.discovery?.solid ?? theme.palette.primary.main;
  const infoColor = status?.info?.fg ?? theme.palette.info.main;
  const dangerColor = status?.danger?.fg ?? theme.palette.error.main;
  const warnColor = status?.warning?.solid ?? theme.palette.warning.main;

  const laneColors = useMemo(
    () => ({
      [LIVE_TURN_ROLE.AGENT]: agentColor,
      [LIVE_TURN_ROLE.CALLER]: alpha(theme.palette.text.secondary, 0.75),
      [LIVE_TURN_ROLE.WORKER]: alpha(agentColor, 0.65),
      [LIVE_TURN_ROLE.SYSTEM]: alpha(infoColor, 0.85),
    }),
    [agentColor, infoColor, theme.palette.text.secondary],
  );

  const markerColors = useMemo(
    () => ({
      [CALL_MARKER_KIND.FLAG]: dangerColor,
      [CALL_MARKER_KIND.CUTIN]: warnColor,
      [CALL_MARKER_KIND.PAUSE]: warnColor,
      [CALL_MARKER_KIND.TOOL]: agentColor,
      [CALL_MARKER_KIND.HANDOFF]: agentColor,
      [CALL_MARKER_KIND.RETURN]: theme.palette.text.secondary,
    }),
    [agentColor, dangerColor, theme.palette.text.secondary, warnColor],
  );

  return { agentColor, infoColor, dangerColor, laneColors, markerColors };
}
