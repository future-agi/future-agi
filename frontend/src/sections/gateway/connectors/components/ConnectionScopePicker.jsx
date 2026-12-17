import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import FormControlLabel from "@mui/material/FormControlLabel";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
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
  const isPersonal = scope === CONNECTION_SCOPES.PERSONAL;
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
        borderColor: "status.neutral.border",
        bgcolor: "status.neutral.bg",
        color: "status.neutral.fg",
        typography: size === "medium" ? "s1" : "s3",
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

      {/* Native radios: one Tab stop for the group, arrow keys move and
          select, and `disabled` takes the whole group out of the tab order. */}
      <RadioGroup
        aria-labelledby={labelId}
        value={value}
        onChange={(event) => !disabled && onChange(event.target.value)}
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
            <FormControlLabel
              key={option.id}
              value={option.id}
              disabled={disabled}
              data-testid={`connection-scope-option-${option.id}`}
              control={<Radio size="small" />}
              labelPlacement="start"
              label={
                <Box
                  component="span"
                  sx={{
                    display: "flex",
                    flexDirection: "column",
                    alignItems: "flex-start",
                    gap: 0.75,
                    minWidth: 0,
                  }}
                >
                  <Box
                    component="span"
                    sx={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 0.75,
                      minWidth: 0,
                    }}
                  >
                    <Box
                      component="span"
                      sx={{
                        width: 24,
                        height: 24,
                        borderRadius: 1,
                        display: "inline-flex",
                        alignItems: "center",
                        justifyContent: "center",
                        flexShrink: 0,
                        bgcolor: selected
                          ? alpha(
                              theme.palette.primary.main,
                              isDark ? 0.25 : 0.14,
                            )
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
                      component="span"
                      typography="s2"
                      fontWeight={600}
                      color="text.primary"
                      sx={{ lineHeight: 1.25 }}
                    >
                      {option.title}
                    </Typography>
                  </Box>

                  {isRecommended && (
                    <Box
                      component="span"
                      sx={{
                        px: 0.75,
                        py: 0.15,
                        borderRadius: 0.75,
                        typography: "s3",
                        fontWeight: 600,
                        border: "1px solid",
                        borderColor: "status.neutral.border",
                        bgcolor: "status.neutral.bg",
                        color: "status.neutral.fg",
                      }}
                    >
                      Recommended default
                    </Box>
                  )}

                  <Typography
                    component="span"
                    typography="s3"
                    color="text.secondary"
                    sx={{ lineHeight: 1.45 }}
                  >
                    {option.description}
                  </Typography>
                </Box>
              }
              sx={{
                m: 0,
                alignItems: "flex-start",
                justifyContent: "space-between",
                gap: 1,
                p: 1.35,
                borderRadius: 1.5,
                border: "1px solid",
                borderColor: selected ? "primary.main" : "divider",
                bgcolor: selected
                  ? alpha(theme.palette.primary.main, isDark ? 0.14 : 0.06)
                  : "background.paper",
                transition:
                  "border-color 140ms ease, background-color 140ms ease",
                "& .MuiFormControlLabel-label": { flex: 1, minWidth: 0 },
                "& .MuiRadio-root": { p: 0.25 },
                "&:hover": disabled
                  ? undefined
                  : {
                      borderColor: selected ? "primary.main" : "text.secondary",
                    },
                "&:has(input:focus-visible)": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                  outlineOffset: 2,
                },
              }}
            />
          );
        })}
      </RadioGroup>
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
