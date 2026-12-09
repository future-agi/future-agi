import type { ReactNode } from "react";
import { Box, Stack, Typography } from "@mui/material";
import type { BoxProps } from "@mui/material";

type Props = {
  label: string;
  count: number;
  note?: string;
  action?: ReactNode;
  children?: ReactNode;
} & Omit<BoxProps, "children">;

/** One row of the box: its label and count, a quiet note, an action on the right, then what it lists. */
export default function NoteRow({
  label,
  count,
  note,
  action,
  children,
  ...rest
}: Props) {
  return (
    <Box
      sx={{
        px: 1.5,
        pt: 1,
        pb: 1,
        "& + &": { borderTop: "1px solid", borderColor: "divider" },
      }}
      {...rest}
    >
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography sx={{ typography: "s1", flex: 1, minWidth: 0 }}>
          <Box component="span" sx={{ fontWeight: "fontWeightSemiBold" }}>
            {label}
          </Box>
          <Box component="span" sx={{ color: "text.secondary" }}>
            {` · ${count}`}
          </Box>
          {note && (
            <Box
              component="span"
              sx={{ typography: "s3", color: "text.tertiary" }}
            >
              {` · ${note}`}
            </Box>
          )}
        </Typography>
        {action}
      </Stack>
      <Box sx={{ minWidth: 0, mt: 0.5 }}>{children}</Box>
    </Box>
  );
}
