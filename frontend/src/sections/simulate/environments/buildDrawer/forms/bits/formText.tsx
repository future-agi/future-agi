import type { ReactNode } from "react";
import { Box, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { T12 } from "../../drawerStyles";

/** A section label above a control: 12px semibold, quiet. */
export function Label({ children }: { children?: ReactNode }) {
  return (
    <Typography
      sx={{
        ...T12,
        fontWeight: 600,
        color: "text.secondary",
        letterSpacing: 0.4,
      }}
    >
      {children}
    </Typography>
  );
}

/** Text with a trailing info icon whose tooltip says the rest. */
export function HintLine({ text, hint }: { text?: ReactNode; hint?: string }) {
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
    >
      {text}
      {hint && (
        <CustomTooltip show title={hint} arrow size="small">
          <Iconify
            icon="solar:info-circle-linear"
            width={13}
            aria-label={hint}
            sx={{ color: "text.disabled", cursor: "help", flexShrink: 0 }}
          />
        </CustomTooltip>
      )}
    </Box>
  );
}

export function Helper({
  children,
  error = false,
}: {
  children?: ReactNode;
  error?: boolean;
}) {
  if (!children) return null;
  return (
    <Typography
      role={error ? "alert" : undefined}
      sx={{ ...T12, color: error ? "error.main" : "text.secondary", mt: 0.5 }}
    >
      {children}
    </Typography>
  );
}
