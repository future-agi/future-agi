import { useEffect, useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";

export interface BulkActionConfirmDialogProps {
  open: boolean;
  title: string;
  description: string;
  confirmLabel: string;
  confirmColor?: "primary" | "error";
  command?: string;
  onClose: () => void;
  onConfirm: () => void;
}

export default function BulkActionConfirmDialog({
  open,
  title,
  description,
  confirmLabel,
  confirmColor = "primary",
  command,
  onClose,
  onConfirm,
}: BulkActionConfirmDialogProps) {
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!open) setCopied(false);
  }, [open]);

  const handleCopyCommand = async () => {
    if (!command || !navigator?.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };

  return (
    <ConfirmDialog
      open={open}
      onClose={onClose}
      title={title}
      content={
        <Stack spacing={1.5}>
          <Typography component="span" sx={{ typography: "m3" }}>
            {description}
          </Typography>
          {command && (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
                px: 1.25,
                py: 0.75,
                borderRadius: 1,
                bgcolor: "background.neutral",
                border: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography
                component="code"
                noWrap
                sx={{
                  typography: "code_sm",
                  color: "text.secondary",
                  flex: 1,
                  minWidth: 0,
                }}
              >
                {command}
              </Typography>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                aria-label="Copy as command"
                startIcon={
                  <Iconify
                    icon={
                      copied
                        ? "solar:check-circle-linear"
                        : "solar:copy-linear"
                    }
                    width={13}
                  />
                }
                onClick={handleCopyCommand}
                sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
              >
                {copied ? "Copied" : "Copy as command"}
              </Button>
            </Box>
          )}
        </Stack>
      }
      action={
        <Button
          size="small"
          variant="contained"
          color={confirmColor}
          onClick={onConfirm}
        >
          {confirmLabel}
        </Button>
      }
    />
  );
}
