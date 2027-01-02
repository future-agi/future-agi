import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  REASONING_LEVEL_META,
  normalizeReasoningLevels,
  parseReasoningEffort,
  reasoningLevelLabel,
} from "./reasoningCapabilities";

/**
 * Compact inline Thinking Level pill mounted directly beside the model picker.
 *
 * - Hidden cleanly when the selected model does not support reasoning (unless
 *   `showWhenUnsupported` is true, in which case a muted disabled pill with an
 *   explanatory tooltip is rendered).
 * - `value === null` (or omitted) means "Auto (Default)" — models keep their
 *   native reasoning behavior unless explicitly overridden.
 * - Selecting "Auto (Default)" emits `onChange(null)` for clean reset semantics.
 */
export default function ThinkingLevelPill({
  value = null,
  onChange,
  levels = [],
  supportsReasoning,
  modelName = "",
  disabled = false,
  compact = false,
  showWhenUnsupported = false,
  size = "sm",
  testId = "thinking-level-pill",
}) {
  const [anchorEl, setAnchorEl] = useState(null);
  const validLevels = useMemo(() => normalizeReasoningLevels(levels), [levels]);
  const supported =
    supportsReasoning !== undefined
      ? Boolean(supportsReasoning) && validLevels.length > 0
      : validLevels.length > 0;

  const normalizedValue = useMemo(() => {
    const parsed = parseReasoningEffort(value);
    if (!parsed) return null;
    return validLevels.includes(parsed) ? parsed : null;
  }, [value, validLevels]);

  if (!supported) {
    if (!showWhenUnsupported) return null;
    return (
      <Tooltip
        title={
          modelName
            ? `Thinking level is not supported by ${modelName}.`
            : "This model does not support thinking level."
        }
        arrow
        placement="top"
      >
        <span>
          <ButtonBase
            disabled
            data-testid={testId}
            aria-label="Thinking level: Not supported"
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.5,
              px: 1,
              py: size === "md" ? 0.5 : 0.4,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "6px",
              bgcolor: "action.disabledBackground",
              color: "text.disabled",
              cursor: "default",
            }}
          >
            <Iconify
              icon="solar:lightbulb-bolt-linear"
              width={13}
              sx={{ color: "text.disabled", flexShrink: 0 }}
            />
            <Typography
              component="span"
              sx={{ fontSize: 11, lineHeight: "14px", color: "text.disabled" }}
            >
              {compact ? "Thinking" : "Thinking: Off"}
            </Typography>
          </ButtonBase>
        </span>
      </Tooltip>
    );
  }

  const isCustom = normalizedValue !== null;
  const pillLabel = reasoningLevelLabel(normalizedValue, { compact });
  const open = Boolean(anchorEl);

  const hasRawValue =
    value !== null && value !== undefined && String(value).trim() !== "";

  const handleSelect = (nextLevel) => {
    setAnchorEl(null);
    if (
      nextLevel === null
        ? normalizedValue !== null || hasRawValue
        : nextLevel !== normalizedValue
    ) {
      onChange?.(nextLevel);
    }
  };

  return (
    <>
      <Tooltip
        title={
          isCustom
            ? `Thinking level: ${REASONING_LEVEL_META[normalizedValue]?.menuLabel}`
            : "Thinking level: Auto (model default)"
        }
        arrow
        placement="top"
      >
        <ButtonBase
          disabled={disabled}
          data-testid={testId}
          aria-label={`Thinking level: ${isCustom ? REASONING_LEVEL_META[normalizedValue]?.label : "Auto"}`}
          aria-haspopup="menu"
          aria-expanded={open}
          onClick={(e) => {
            e.stopPropagation();
            if (!disabled) setAnchorEl(e.currentTarget);
          }}
          sx={{
            minWidth: 0,
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            px: 1,
            py: size === "md" ? 0.5 : 0.4,
            border: "1px solid",
            borderColor: isCustom ? "text.secondary" : "divider",
            borderRadius: "6px",
            bgcolor: isCustom ? "action.selected" : "action.hover",
            color: "text.primary",
            cursor: disabled ? "default" : "pointer",
            opacity: disabled ? 0.6 : 1,
            "&:hover": disabled ? {} : { borderColor: "text.secondary" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "primary.main",
              outlineOffset: 1,
            },
            transition: "border-color 0.15s, background-color 0.15s",
          }}
        >
          <Iconify
            icon="solar:lightbulb-bolt-linear"
            width={13}
            sx={{
              color: isCustom ? "text.primary" : "text.secondary",
              flexShrink: 0,
            }}
          />
          <Typography
            component="span"
            noWrap
            sx={{
              fontSize: 11,
              lineHeight: "14px",
              fontWeight: isCustom ? 500 : 400,
              color: isCustom ? "text.primary" : "text.secondary",
            }}
          >
            {pillLabel}
          </Typography>
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={12}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
        </ButtonBase>
      </Tooltip>

      <Menu
        anchorEl={anchorEl}
        open={open}
        onClose={() => setAnchorEl(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        MenuListProps={{
          "aria-label": "Thinking level options",
          dense: true,
        }}
        slotProps={{
          paper: {
            sx: {
              minWidth: 216,
              maxWidth: 280,
              mt: 0.5,
              p: 0.5,
            },
          },
        }}
      >
        <MenuItem
          selected={normalizedValue === null}
          data-testid="thinking-level-option-auto"
          onClick={() => handleSelect(null)}
          sx={{
            borderRadius: "6px",
            px: 1,
            py: 0.75,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1,
          }}
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography
              component="div"
              sx={{
                fontSize: 12,
                lineHeight: "16px",
                fontWeight: normalizedValue === null ? 500 : 400,
                color: "text.primary",
              }}
            >
              {REASONING_LEVEL_META.auto.menuLabel}
            </Typography>
            <Typography
              component="div"
              sx={{
                fontSize: 11,
                lineHeight: "14px",
                color: "text.tertiary",
              }}
            >
              {(REASONING_LEVEL_META.auto.description || REASONING_LEVEL_META.auto.hint)}
            </Typography>
          </Box>
          {normalizedValue === null && (
            <Iconify
              icon="solar:check-linear"
              width={14}
              sx={{ color: "text.primary", flexShrink: 0 }}
            />
          )}
        </MenuItem>

        {validLevels.map((lvl) => {
          const meta = REASONING_LEVEL_META[lvl];
          if (!meta) return null;
          const active = normalizedValue === lvl;
          return (
            <MenuItem
              key={lvl}
              selected={active}
              data-testid={`thinking-level-option-${lvl}`}
              onClick={() => handleSelect(lvl)}
              sx={{
                borderRadius: "6px",
                px: 1,
                py: 0.75,
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
              }}
            >
              <Box sx={{ minWidth: 0 }}>
                <Typography
                  component="div"
                  sx={{
                    fontSize: 12,
                    lineHeight: "16px",
                    fontWeight: active ? 500 : 400,
                    color: "text.primary",
                  }}
                >
                  {meta.menuLabel}
                </Typography>
                <Typography
                  component="div"
                  sx={{
                    fontSize: 11,
                    lineHeight: "14px",
                    color: "text.tertiary",
                  }}
                >
                  {(meta.description || meta.hint)}
                </Typography>
              </Box>
              {active && (
                <Iconify
                  icon="solar:check-linear"
                  width={14}
                  sx={{ color: "text.primary", flexShrink: 0 }}
                />
              )}
            </MenuItem>
          );
        })}
      </Menu>
    </>
  );
}

ThinkingLevelPill.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func,
  levels: PropTypes.arrayOf(PropTypes.string),
  supportsReasoning: PropTypes.bool,
  modelName: PropTypes.string,
  disabled: PropTypes.bool,
  compact: PropTypes.bool,
  showWhenUnsupported: PropTypes.bool,
  size: PropTypes.oneOf(["sm", "md"]),
  testId: PropTypes.string,
};
