import { useMemo } from "react";
import { useTheme } from "@mui/material";
import { statusColors } from "src/utils/runStatus";
import { seriesColor } from "src/theme/data-colors";
import { OTHER_PARTY_SERIES, WORLD_ACTOR_SERIES } from "./constants";

// ─────────────────────────────────────────────────────────────────────────────
// Speaker colors (theme-aware via palette lookup)
// ─────────────────────────────────────────────────────────────────────────────
// Shared by the voice and chat transcripts, so a speaker reads the same in both.
const useSpeakerColors = () => {
  const theme = useTheme();
  return useMemo(() => {
    // A theme without the data palette (a bare test theme) falls back to grey.
    const series = (n) => {
      try {
        return seriesColor(theme, n) || theme.palette.text.secondary;
      } catch {
        return theme.palette.text.secondary;
      }
    };
    return {
      assistant:
        theme.palette.mode === "dark"
          ? theme.palette.primary.light
          : theme.palette.primary.main,
      // The caller (customer) reads orange, as in the live product — the
      // design system's orange data colour (light and dark).
      user: theme.palette.data?.[5] || statusColors(theme, "warning").fg,
      system: theme.palette.text.secondary,
      tool: statusColors(theme, "warning").fg,
      actor: series(OTHER_PARTY_SERIES),
      world_actor: series(WORLD_ACTOR_SERIES),
      others: series(OTHER_PARTY_SERIES),
      unknown: theme.palette.text.disabled,
    };
  }, [theme]);
};

export default useSpeakerColors;
