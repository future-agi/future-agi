import type { ReactNode } from "react";
import { Box } from "@mui/material";

export default function WorkspaceColumn({ children }: { children: ReactNode }) {
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {children}
    </Box>
  );
}
