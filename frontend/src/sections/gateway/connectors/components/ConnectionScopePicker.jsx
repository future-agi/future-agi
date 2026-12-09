import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

import {
  CONNECTION_SCOPES,
  CONNECTION_SCOPE_OPTIONS,
} from "../connection-scope";

export function ConnectionScopeBadge({
  scope,
  ownerLabel,
  size = "small",
  testId,
}) {
  const theme = useTheme();
  const isPersonal = scope === CONNECTION_SCOPES.PERSONAL;
  const isDark = theme.palette.mode === "dark";
  const accent = isPersonal
    ? theme.palette.primary.main
    : theme.palette.info.main;
  const label = isPersonal
    ? ownerLabel && ownerLabel !== "Only you"
      ? `Personal · ${ownerLabel}`
      : "Personal · Only you"
    : "Workspace · Shared";

  return (
    <Box
      component="span"
      data-testid={testId || `connection-scope-badge-${isPersonal ? "personal" : "workspace"}`}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        px: size === "medium" ? 1 : 0.85,
        py: size === "medium" ? 0.35 : 0.2,
        borderRadius: 99,
        border: "1px solid",
        borderColor: alpha(accent, isDark ? 0.38 : 0.28),
        bgcolor: alpha(accent, isDark ? 0.14 : 0.08),
        color: isPersonal
          ? isDark
            ? theme.palette.primary.light
            : theme.palette.primary.dark
          : isDark
            ? theme.palette.info.light
            : theme.palette.info.dark,
        fontSize: size === "medium" ? 12 : 11,
        fontWeight: 600,
        lineHeight: 1.35,
        whiteSpace: "nowrap",
        maxWidth: "100%",
      }}
    >
      <Iconify
        icon={isPersonal ? "solar:lock-keyhole-bold" : "solar:users-group-rounded-bold"}
        width={size === "medium" ? 13 : 12}
      />
      <span>{label}</span>
    </Box>
  );
}

ConnectionScopeBadge.propTypes = {
  scope: PropTypes.oneOf([
    CONNECTION_SCOPES.PERSONAL,
    CONNECTION_SCOPES.WORKSPACE,
  ]).isRequired,
  ownerLabel: PropTypes.string,
  size: PropTypes.oneOf(["small", "medium"]),
  testId: PropTypes.string,
};

export default function ConnectionScopePicker({
  value,
  onChange,
  defaultScope,
  disabled = false,
}) {
  const theme = useTheme();
  const labelId = useId();
  const isDark = theme.palette.mode === "dark";

  return (
    <Box
      role="radiogroup"
      aria-labelledby={labelId}
      data-testid="connection-scope-picker"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
        }}
      >
        <Typography
          id={labelId}
          component="span"
          typography="s2"
          fontWeight={600}
          color="text.primary"
        >
          Who can use this connection?
        </Typography>
        <Typography typography="s3" color="text.secondary">
          Changeable anytime
        </Typography>
      </Box>

      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
          gap: 1,
        }}
      >
        {CONNECTION_SCOPE_OPTIONS.map((option) => {
          const selected = value === option.id;
          const isPersonal = option.id === CONNECTION_SCOPES.PERSONAL;
          const isRecommended = defaultScope === option.id;

          return (
            <ButtonBase
              key={option.id}
              type="button"
              role="radio"
              aria-checked={selected}
              disabled={disabled}
              data-testid={`connection-scope-option-${option.id}`}
              onClick={() => !disabled && onChange(option.id)}
              sx={{
                display: "flex",
                flexDirection: "column",
                alignItems: "flex-start",
                textAlign: "left",
                gap: 0.75,
                p: 1.35,
                borderRadius: 1.5,
                border: "1px solid",
                borderColor: selected ? "primary.main" : "divider",
                bgcolor: selected
                  ? alpha(theme.palette.primary.main, isDark ? 0.14 : 0.06)
                  : "background.paper",
                opacity: disabled ? 0.6 : 1,
                transition:
                  "border-color 140ms ease, background-color 140ms ease",
                "&:hover": disabled
                  ? undefined
                  : {
                      borderColor: selected ? "primary.main" : "text.secondary",
                    },
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                  outlineOffset: 2,
                },
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  width: "100%",
                  gap: 1,
                }}
              >
                <Box
                  sx={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 0.75,
                    minWidth: 0,
                  }}
                >
                  <Box
                    sx={{
                      width: 24,
                      height: 24,
                      borderRadius: 1,
                      display: "inline-flex",
                      alignItems: "center",
                      justifyContent: "center",
                      flexShrink: 0,
                      bgcolor: selected
                        ? alpha(theme.palette.primary.main, isDark ? 0.25 : 0.14)
                        : alpha(theme.palette.text.primary, 0.06),
                      color: selected ? "primary.main" : "text.secondary",
                    }}
                  >
                    <Iconify
                      icon={
                        isPersonal
                          ? "solar:lock-keyhole-bold"
                          : "solar:users-group-rounded-bold"
                      }
                      width={14}
                    />
                  </Box>
                  <Typography
                    typography="s2"
                    fontWeight={600}
                    color="text.primary"
                    sx={{ lineHeight: 1.25 }}
                  >
                    {option.title}
                  </Typography>
                </Box>

                <Box
                  aria-hidden="true"
                  sx={{
                    width: 16,
                    height: 16,
                    borderRadius: "50%",
                    border: "2px solid",
                    borderColor: selected ? "primary.main" : "text.disabled",
                    display: "inline-flex",
                    alignItems: "center",
                    justifyContent: "center",
                    flexShrink: 0,
                  }}
                >
                  {selected && (
                    <Box
                      sx={{
                        width: 8,
                        height: 8,
                        borderRadius: "50%",
                        bgcolor: "primary.main",
                      }}
                    />
                  )}
                </Box>
              </Box>

              {isRecommended && (
                <Box
                  component="span"
                  sx={{
                    px: 0.75,
                    py: 0.15,
                    borderRadius: 0.75,
                    fontSize: 10.5,
                    fontWeight: 600,
                    bgcolor: alpha(
                      theme.palette.success.main,
                      isDark ? 0.16 : 0.1,
                    ),
                    color: isDark ? "success.light" : "success.dark",
                  }}
                >
                  Recommended default
                </Box>
              )}

              <Typography
                typography="s3"
                color="text.secondary"
                sx={{ lineHeight: 1.45 }}
              >
                {option.description}
              </Typography>
            </ButtonBase>
          );
        })}
      </Box>
    </Box>
  );
}

ConnectionScopePicker.propTypes = {
  value: PropTypes.oneOf([
    CONNECTION_SCOPES.PERSONAL,
    CONNECTION_SCOPES.WORKSPACE,
  ]).isRequired,
  onChange: PropTypes.func.isRequired,
  defaultScope: PropTypes.oneOf([
    CONNECTION_SCOPES.PERSONAL,
    CONNECTION_SCOPES.WORKSPACE,
  ]),
  disabled: PropTypes.bool,
};
