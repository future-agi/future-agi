import type { ReactNode } from "react";
import { Box, Stack, Typography } from "@mui/material";

interface PanelHeaderProps {
  title: string;
  subtitle: string;
  // Controls beside the title, such as a mode switch.
  children?: ReactNode;
}

// The top of a source panel in the Add scenarios drawer: its name and one line.
export default function PanelHeader({
  title,
  subtitle,
  children,
}: PanelHeaderProps) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ px: 2, py: 1.5, borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Box flex={1} minWidth={0}>
        <Typography sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}>
          {title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {subtitle}
        </Typography>
      </Box>
      {children}
    </Stack>
  );
}
