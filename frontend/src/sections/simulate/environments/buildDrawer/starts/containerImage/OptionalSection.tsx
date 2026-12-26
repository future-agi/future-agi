import type { ReactNode } from "react";
import { Box, Button, Collapse, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import { BTN_SX } from "../../drawerStyles";

/** Fields most images don't need, behind a button that shows them. */
export default function OptionalSection({
  title,
  open,
  disabled,
  onToggle,
  children,
}: {
  title: string;
  open: boolean;
  disabled?: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  return (
    <Box>
      <Button
        size="small"
        color="inherit"
        disabled={disabled}
        aria-expanded={open}
        onClick={onToggle}
        startIcon={
          <Iconify
            icon={
              open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
            }
            width={13}
          />
        }
        sx={{ ...BTN_SX, px: 0.5, color: "text.secondary" }}
      >
        {title}
      </Button>
      <Collapse in={open} unmountOnExit>
        <Stack
          spacing={1.25}
          sx={{
            mt: 1,
            p: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "6px",
            bgcolor: "action.hover",
          }}
        >
          {children}
        </Stack>
      </Collapse>
    </Box>
  );
}
