import type { MouseEvent } from "react";
import { Box, Button, ButtonBase, IconButton, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

export interface MustPassButtonProps {
  active: boolean;
  failing?: boolean;
  scenarioName?: string;
  disabled?: boolean;
  disabledReason?: string;
  variant?: "icon" | "button" | "pill";
  showLabel?: boolean;
  onToggle?: () => void;
}

export default function MustPassButton({
  active,
  failing = false,
  scenarioName,
  disabled = false,
  disabledReason,
  variant = "icon",
  showLabel = true,
  onToggle,
}: MustPassButtonProps) {
  const targetName = scenarioName || "scenario";
  const ariaLabel = active
    ? `Remove must pass from ${targetName}`
    : `Mark ${targetName} as must pass`;
  const tooltipTitle =
    disabled && disabledReason
      ? disabledReason
      : active && failing
        ? "Must pass (failing now): a failure blocks the release. Click to remove."
        : active
          ? "Must pass: a failure blocks the release. Click to remove."
          : "Mark as must pass";

  const handleClick = (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    onToggle?.();
  };

  const iconName = active ? "solar:shield-check-bold" : "solar:shield-linear";
  const pillIconName = active
    ? "solar:shield-check-linear"
    : "solar:shield-linear";

  let control;
  if (variant === "pill") {
    const ringBorderColor = active
      ? failing
        ? "status.danger.border"
        : "status.discovery.border"
      : "divider";
    const ringBgColor = active
      ? failing
        ? "status.danger.bg"
        : "status.discovery.bg"
      : "transparent";
    const accentColor = active
      ? failing
        ? "status.danger.fg"
        : "primary.main"
      : "text.tertiary";

    control = (
      <ButtonBase
        type="button"
        disabled={disabled}
        aria-label={ariaLabel}
        aria-description={active && failing ? "Failing now" : undefined}
        aria-pressed={active}
        onClick={handleClick}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: showLabel ? 0.75 : 0,
          px: showLabel ? 0.5 : 0,
          py: 0.25,
          borderRadius: "6px",
          flexShrink: 0,
          whiteSpace: "nowrap",
          transition: "background-color 120ms ease",
          "&:hover:not(:disabled)": {
            bgcolor: "action.hover",
          },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: 2,
          },
          "&:disabled": {
            opacity: 0.48,
            cursor: "default",
          },
        }}
      >
        <Box
          component="span"
          sx={{
            width: 22,
            height: 22,
            borderRadius: "50%",
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            flexShrink: 0,
            border: "1px solid",
            borderColor: ringBorderColor,
            bgcolor: ringBgColor,
            color: accentColor,
          }}
        >
          <Iconify icon={pillIconName} width={14} />
        </Box>
        {showLabel && (
          <Typography
            component="span"
            sx={{
              typography: "s1",
              fontWeight: "fontWeightMedium",
              color: active
                ? failing
                  ? "status.danger.fg"
                  : "primary.main"
                : "text.secondary",
            }}
          >
            Must pass
          </Typography>
        )}
      </ButtonBase>
    );
  } else if (variant === "button") {
    control = (
      <Button
        size="small"
        variant="outlined"
        color={active ? (failing ? "error" : "primary") : "inherit"}
        disabled={disabled}
        aria-label={ariaLabel}
        aria-description={active && failing ? "Failing now" : undefined}
        aria-pressed={active}
        onClick={handleClick}
        startIcon={<Iconify icon={iconName} width={14} />}
        sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
      >
        Must pass
      </Button>
    );
  } else {
    control = (
      <IconButton
        size="small"
        disabled={disabled}
        aria-label={ariaLabel}
        aria-description={active && failing ? "Failing now" : undefined}
        aria-pressed={active}
        onClick={handleClick}
        sx={{
          width: 24,
          p: 0.25,
          bgcolor: active
            ? failing
              ? "status.danger.bg"
              : "primary.lighter"
            : "transparent",
          color: active
            ? failing
              ? "status.danger.fg"
              : "primary.main"
            : "text.tertiary",
          "&:hover": {
            bgcolor: active
              ? failing
                ? "status.danger.bg"
                : "primary.lighter"
              : "action.hover",
            color: active
              ? failing
                ? "status.danger.fg"
                : "primary.dark"
              : "text.secondary",
          },
        }}
      >
        <Iconify icon={iconName} width={16} />
      </IconButton>
    );
  }

  return (
    <Tooltip arrow title={tooltipTitle}>
      <Box component="span" sx={{ display: "inline-flex", flexShrink: 0 }}>
        {control}
      </Box>
    </Tooltip>
  );
}
