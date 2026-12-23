import type { ReactNode } from "react";
import { Box, Stack, Typography } from "@mui/material";
import { T13 } from "../../drawerStyles";

interface CardRowProps {
  label: string;
  children?: ReactNode;
}

/** A labelled line of a card. */
export default function CardRow({ label, children }: CardRowProps) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{
        px: 2,
        py: 1.25,
        // A line under each row but the last: the card's head already draws the
        // line above the first one.
        borderBottom: "1px solid",
        borderColor: "divider",
        "&:last-child": { borderBottom: "none" },
      }}
    >
      <Typography
        sx={{ ...T13, color: "text.secondary", width: 104, flexShrink: 0 }}
      >
        {label}
      </Typography>
      <Box sx={{ ...T13, minWidth: 0, flex: 1 }}>{children}</Box>
    </Stack>
  );
}
