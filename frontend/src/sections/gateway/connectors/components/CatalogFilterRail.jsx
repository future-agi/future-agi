import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Divider from "@mui/material/Divider";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

const FOCUS_SX = {
  outline: "2px solid",
  outlineColor: "border.focus",
  outlineOffset: 2,
};

function RailToggleRow({
  label,
  hint,
  count,
  checked,
  onChange,
  icon,
  testId,
}) {
  return (
    <Box
      component="label"
      data-testid={testId}
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 1,
        py: 0.5,
        cursor: "pointer",
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 0.75,
          minWidth: 0,
          flex: 1,
        }}
      >
        {icon && (
          <Iconify
            icon={icon}
            width={14}
            sx={{
              color: checked ? "primary.main" : "text.secondary",
              mt: 0.25,
              flexShrink: 0,
            }}
          />
        )}
        <Box sx={{ minWidth: 0, flex: 1 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
            <Typography
              typography="s2"
              fontWeight={checked ? 600 : 500}
              color="text.primary"
              noWrap
            >
              {label}
            </Typography>
            {typeof count === "number" && (
              <Typography
                typography="s3"
                color="text.secondary"
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                ({count.toLocaleString()})
              </Typography>
            )}
          </Box>
          {hint && (
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ display: "block", lineHeight: 1.3 }}
            >
              {hint}
            </Typography>
          )}
        </Box>
      </Box>
      <Switch
        size="small"
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
        inputProps={{ "aria-label": label }}
      />
    </Box>
  );
}

RailToggleRow.propTypes = {
  label: PropTypes.string.isRequired,
  hint: PropTypes.string,
  count: PropTypes.number,
  checked: PropTypes.bool.isRequired,
  onChange: PropTypes.func.isRequired,
  icon: PropTypes.string,
  testId: PropTypes.string,
};

export default function CatalogFilterRail({
  categories,
  categoryCounts,
  totalCount = 0,
  selectedCategory,
  onSelectCategory,
  oneClickOnly = false,
  onToggleOneClick,
  oneClickCount = 0,
  instantOnly = false,
  onToggleInstant,
  instantCount = 0,
  triggersOnly = false,
  onToggleTriggers,
  triggersCount = 0,
  scopeFilter = "all",
  onScopeFilterChange,
  scopeCounts,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  return (
    <Box
      component="aside"
      aria-label="Connector filters"
      data-testid="catalog-filter-rail"
      sx={{
        width: { xs: "100%", lg: 232 },
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        p: 1.5,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        alignSelf: "flex-start",
        position: { lg: "sticky" },
        top: { lg: 16 },
        minWidth: 0,
      }}
    >
      {/* Quick capability toggles */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
        <Typography
          typography="s3"
          fontWeight="fontWeightMedium"
          color="text.secondary"
          sx={{ mb: 0.25 }}
        >
          Quick filters
        </Typography>
        <RailToggleRow
          label="1-Click Connect"
          hint="No OAuth app setup"
          count={oneClickCount}
          checked={oneClickOnly}
          onChange={onToggleOneClick}
          icon="solar:lightbulb-bolt-linear"
          testId="rail-toggle-one-click"
        />
        <RailToggleRow
          label="Instant"
          hint="Zero API key"
          count={instantCount}
          checked={instantOnly}
          onChange={onToggleInstant}
          icon="solar:bolt-linear"
          testId="rail-toggle-instant"
        />
        {triggersCount > 0 && (
          <RailToggleRow
            label="Has Triggers"
            hint="Event & webhook triggers"
            count={triggersCount}
            checked={triggersOnly}
            onChange={onToggleTriggers}
            icon="solar:bell-bing-linear"
            testId="rail-toggle-triggers"
          />
        )}
      </Box>

      {/* Personal vs Workspace / Shared toggle */}
      {onScopeFilterChange && (
        <>
          <Divider />
          <Box
            role="group"
            aria-label="Connections scope"
            data-testid="rail-scope-filter"
            sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}
          >
            <Typography
              typography="s3"
              fontWeight="fontWeightMedium"
              color="text.secondary"
              sx={{ mb: 0.25 }}
            >
              Connections
            </Typography>
            {[
              {
                id: "all",
                label: "All apps",
                count: totalCount,
                icon: "solar:widget-4-linear",
              },
              {
                id: "personal",
                label: "Personal",
                count: scopeCounts?.personal ?? 0,
                icon: "solar:lock-keyhole-linear",
              },
              {
                id: "workspace",
                label: "Shared / Workspace",
                count: scopeCounts?.workspace ?? 0,
                icon: "solar:users-group-rounded-linear",
              },
            ].map((item) => {
              const selected = scopeFilter === item.id;
              return (
                <ButtonBase
                  key={item.id}
                  type="button"
                  aria-pressed={selected}
                  data-testid={`rail-scope-${item.id}`}
                  onClick={() => onScopeFilterChange(item.id)}
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1,
                    px: 1,
                    py: 0.625,
                    borderRadius: 1,
                    bgcolor: selected
                      ? alpha(theme.palette.primary.main, isDark ? 0.16 : 0.08)
                      : "transparent",
                    color: selected ? "primary.main" : "text.primary",
                    textAlign: "left",
                    width: "100%",
                    transition: "background-color 120ms ease",
                    "&:hover": {
                      bgcolor: selected
                        ? alpha(theme.palette.primary.main, isDark ? 0.2 : 0.1)
                        : "action.hover",
                    },
                    "&:focus-visible": FOCUS_SX,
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
                    <Iconify
                      icon={item.icon}
                      width={14}
                      sx={{
                        color: selected ? "primary.main" : "text.secondary",
                        flexShrink: 0,
                      }}
                    />
                    <Typography
                      typography="s2"
                      fontWeight={selected ? 600 : 400}
                      color={selected ? "primary.main" : "text.primary"}
                      noWrap
                    >
                      {item.label}
                    </Typography>
                  </Box>
                  <Typography
                    typography="s3"
                    color={selected ? "primary.main" : "text.secondary"}
                    sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
                  >
                    {item.count.toLocaleString()}
                  </Typography>
                </ButtonBase>
              );
            })}
          </Box>
        </>
      )}

      {/* Categories with live counts */}
      <Divider />
      <Box
        role="group"
        aria-label="Category"
        data-testid="rail-categories"
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 0.25,
          maxHeight: { lg: 420 },
          overflowY: { lg: "auto" },
          pr: 0.25,
        }}
      >
        <Typography
          typography="s3"
          fontWeight="fontWeightMedium"
          color="text.secondary"
          sx={{ mb: 0.5 }}
        >
          Categories
        </Typography>
        <ButtonBase
          type="button"
          aria-pressed={!selectedCategory}
          data-testid="rail-category-all"
          onClick={() => onSelectCategory(null)}
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1,
            px: 1,
            py: 0.625,
            borderRadius: 1,
            bgcolor: !selectedCategory
              ? alpha(theme.palette.primary.main, isDark ? 0.16 : 0.08)
              : "transparent",
            color: !selectedCategory ? "primary.main" : "text.primary",
            width: "100%",
            textAlign: "left",
            "&:hover": {
              bgcolor: !selectedCategory
                ? alpha(theme.palette.primary.main, isDark ? 0.2 : 0.1)
                : "action.hover",
            },
            "&:focus-visible": FOCUS_SX,
          }}
        >
          <Typography
            typography="s2"
            fontWeight={!selectedCategory ? 600 : 400}
            color={!selectedCategory ? "primary.main" : "text.primary"}
            noWrap
          >
            All
          </Typography>
          <Typography
            typography="s3"
            color={!selectedCategory ? "primary.main" : "text.secondary"}
            sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
          >
            {totalCount.toLocaleString()}
          </Typography>
        </ButtonBase>
        {(categories || []).map(({ id, label }) => {
          const selected = selectedCategory === id;
          const count = categoryCounts?.get(id) ?? 0;
          if (count === 0 && !selected) return null;
          return (
            <ButtonBase
              key={id}
              type="button"
              aria-pressed={selected}
              data-testid={`rail-category-${id}`}
              onClick={() => onSelectCategory(selected ? null : id)}
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
                px: 1,
                py: 0.55,
                borderRadius: 1,
                bgcolor: selected
                  ? alpha(theme.palette.primary.main, isDark ? 0.16 : 0.08)
                  : "transparent",
                color: selected ? "primary.main" : "text.primary",
                width: "100%",
                textAlign: "left",
                "&:hover": {
                  bgcolor: selected
                    ? alpha(theme.palette.primary.main, isDark ? 0.2 : 0.1)
                    : "action.hover",
                },
                "&:focus-visible": FOCUS_SX,
              }}
            >
              <Typography
                typography="s2"
                fontWeight={selected ? 600 : 400}
                color={selected ? "primary.main" : "text.primary"}
                noWrap
              >
                {label}
              </Typography>
              <Typography
                typography="s3"
                color={selected ? "primary.main" : "text.secondary"}
                sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
              >
                {count.toLocaleString()}
              </Typography>
            </ButtonBase>
          );
        })}
      </Box>
    </Box>
  );
}

CatalogFilterRail.propTypes = {
  categories: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, label: PropTypes.string }),
  ).isRequired,
  categoryCounts: PropTypes.instanceOf(Map),
  totalCount: PropTypes.number,
  selectedCategory: PropTypes.string,
  onSelectCategory: PropTypes.func.isRequired,
  oneClickOnly: PropTypes.bool,
  onToggleOneClick: PropTypes.func.isRequired,
  oneClickCount: PropTypes.number,
  instantOnly: PropTypes.bool,
  onToggleInstant: PropTypes.func.isRequired,
  instantCount: PropTypes.number,
  triggersOnly: PropTypes.bool,
  onToggleTriggers: PropTypes.func.isRequired,
  triggersCount: PropTypes.number,
  scopeFilter: PropTypes.oneOf(["all", "personal", "workspace"]),
  onScopeFilterChange: PropTypes.func,
  scopeCounts: PropTypes.shape({
    all: PropTypes.number,
    personal: PropTypes.number,
    workspace: PropTypes.number,
  }),
};
