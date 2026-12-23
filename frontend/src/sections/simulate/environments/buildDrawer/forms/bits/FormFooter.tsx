import type { ReactNode } from "react";
import { Box, CircularProgress, Stack, Typography } from "@mui/material";
import { T12 } from "../../drawerStyles";
import TextLink from "../shared/TextLink";
import { MONO } from "./mono";

export function SourceLine({
  where,
  onChange,
}: {
  where?: ReactNode;
  onChange: () => void;
}) {
  return (
    <Typography
      component="div"
      data-testid="form-source-line"
      sx={{ ...T12, color: "text.secondary" }}
    >
      <Box component="span" sx={{ fontFamily: MONO, color: "text.primary" }}>
        {where}
      </Box>
      {" · "}
      <TextLink onClick={onChange}>Change</TextLink>
    </Typography>
  );
}

export function FormFooter({
  start,
  hint,
  busyLabel,
  children,
}: {
  start?: ReactNode;
  hint?: ReactNode;
  busyLabel?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <Stack
      data-testid="form-footer"
      direction="row"
      alignItems="center"
      spacing={2}
      sx={{
        px: 2.5,
        py: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
        position: "sticky",
        bottom: 0,
        zIndex: 2,
        bgcolor: "background.paper",
      }}
    >
      {start}
      <Box flex={1} />
      {busyLabel ? (
        <Stack direction="row" alignItems="center" spacing={1}>
          <CircularProgress
            size={13}
            thickness={5}
            sx={{ color: "text.secondary" }}
          />
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {busyLabel}
          </Typography>
        </Stack>
      ) : (
        hint && (
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {hint}
          </Typography>
        )
      )}
      {children}
    </Stack>
  );
}
