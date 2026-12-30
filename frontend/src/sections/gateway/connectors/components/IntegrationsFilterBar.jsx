import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import IconButton from "@mui/material/IconButton";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";

import Iconify from "src/components/iconify";
import { visuallyHidden } from "src/components/empty-state/useCopyCode";

import { GatewayIcon } from "../../shell/gateway-icons";
import { CATEGORIES } from "../catalog-model";

const ANY = "any";
const AVAILABILITY = [
  { id: "available", label: "Available to add" },
  { id: "held", label: "Not available in this release" },
];
const PINNED = [
  ...CATEGORIES.map(({ id }) => id),
  "ai",
  "analytics",
  "scheduling",
];
const FOCUS = {
  outline: "2px solid",
  outlineColor: "border.focus",
  outlineOffset: 2,
};
const CONTROL = {
  minHeight: "44px",
  minWidth: "44px",
  "&:focus-visible, &.Mui-focusVisible": FOCUS,
};
// Every control in the top row draws 40 px tall: the search box, the view
// switch's track and both facet selects.
const ROW_HEIGHT = "40px";
// A 44 px icon button inside the 40 px search box keeps its hit area but
// gives 2 px back above and below, so it does not grow the box.
const ADORNMENT = { ...CONTROL, my: "-2px" };
// The view switch's buttons: 36 px inside the theme's 2 px track, so the
// track draws 40 px like its neighbours.
const VIEW_BUTTON = {
  minHeight: "36px",
  minWidth: "44px",
  typography: "s2",
  "&:focus-visible, &.Mui-focusVisible": FOCUS,
};
// The unselected category pill's surface, shared by "More categories".
const pillSurface = (theme) =>
  alpha(
    theme.palette.text.primary,
    theme.palette.mode === "dark" ? 0.04 : 0.025,
  );
const pillHover = (theme) =>
  alpha(
    theme.palette.text.primary,
    theme.palette.mode === "dark" ? 0.09 : 0.06,
  );
const MENU_OPTION = {
  ...CONTROL,
  whiteSpace: "normal",
  overflowWrap: "anywhere",
  "&:focus-visible, &.Mui-focusVisible": { ...FOCUS, outlineOffset: -3 },
};
const MENU = {
  PaperProps: { sx: { maxWidth: "calc(100vw - 32px)", maxHeight: 360 } },
  marginThreshold: 16,
};
const FIELD = {
  minWidth: "min(148px, 100%)",
  maxWidth: "100%",
  "& .MuiOutlinedInput-root": {
    minHeight: ROW_HEIGHT,
    borderRadius: 1.25,
    bgcolor: "background.paper",
  },
  "& .MuiOutlinedInput-root:not(.Mui-focused) .MuiOutlinedInput-notchedOutline":
    { borderColor: "divider" },
  "& .MuiOutlinedInput-root:hover:not(.Mui-focused) .MuiOutlinedInput-notchedOutline":
    { borderColor: "border.control" },
  "& .MuiOutlinedInput-root.Mui-focused": FOCUS,
  "& .MuiSelect-select": {
    minHeight: ROW_HEIGHT,
    boxSizing: "border-box",
    display: "flex",
    alignItems: "center",
    py: 0,
    whiteSpace: "normal",
    overflowWrap: "anywhere",
  },
};
const OPTIONS = PropTypes.arrayOf(
  PropTypes.shape({ id: PropTypes.string, label: PropTypes.string }),
);

function Facet({ name, options, value, onChange }) {
  if (!options.length) return null;
  return (
    <TextField
      select
      size="small"
      SelectProps={{
        renderValue: (id) =>
          `${name}: ${options.find((option) => option.id === id)?.label ?? "Any"}`,
        SelectDisplayProps: { "aria-label": name },
        MenuProps: MENU,
      }}
      value={options.some(({ id }) => id === value) ? value : ANY}
      onChange={({ target }) =>
        onChange(target.value === ANY ? null : target.value)
      }
      sx={FIELD}
    >
      <MenuItem value={ANY} sx={MENU_OPTION}>
        Any
      </MenuItem>
      {options.map(({ id, label }) => (
        <MenuItem key={id} value={id} sx={MENU_OPTION}>
          {label}
        </MenuItem>
      ))}
    </TextField>
  );
}

Facet.propTypes = {
  name: PropTypes.string.isRequired,
  options: OPTIONS.isRequired,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

function CategoryPill({ label, selected, onClick }) {
  return (
    <ButtonBase
      type="button"
      aria-pressed={selected}
      onClick={onClick}
      sx={(theme) => ({
        display: "inline-flex",
        alignItems: "center",
        gap: 0.625,
        px: 1.5,
        py: 0.625,
        minHeight: "32px",
        borderRadius: "9999px",
        border: "1px solid",
        borderColor: selected ? "border.strong" : "divider",
        bgcolor: selected ? "action.selected" : pillSurface(theme),
        color: selected ? "text.primary" : "text.secondary",
        typography: "s2",
        fontWeight: selected ? 600 : 400,
        whiteSpace: "nowrap",
        transition:
          "background-color 140ms ease, border-color 140ms ease, color 140ms ease",
        "&:hover": {
          bgcolor: selected ? "action.selected" : pillHover(theme),
          borderColor: "border.strong",
          color: "text.primary",
        },
        "&:focus-visible": FOCUS,
      })}
    >
      {selected && (
        <Iconify icon="solar:check-read-linear" width={13} aria-hidden />
      )}
      <span>{label}</span>
    </ButtonBase>
  );
}

CategoryPill.propTypes = {
  label: PropTypes.string.isRequired,
  selected: PropTypes.bool.isRequired,
  onClick: PropTypes.func.isRequired,
};

function LayoutModeToggle({ layout, onLayoutChange }) {
  if (!onLayoutChange) return null;
  const options = [
    { id: "grid", label: "Grid view", icon: "overview", text: "Grid" },
    { id: "list", label: "List view", icon: "menu", text: "List" },
  ];
  return (
    <Box
      role="group"
      aria-label="Layout"
      data-testid="connectors-layout-toggle"
      sx={(theme) => ({
        display: "inline-flex",
        alignItems: "center",
        p: 0.375,
        borderRadius: 1.25,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: alpha(
          theme.palette.text.primary,
          theme.palette.mode === "dark" ? 0.04 : 0.03,
        ),
        gap: 0.25,
      })}
    >
      {options.map((opt) => {
        const active = layout === opt.id;
        return (
          <ButtonBase
            key={opt.id}
            type="button"
            aria-label={opt.label}
            aria-pressed={active}
            data-testid={`layout-${opt.id}`}
            onClick={() => onLayoutChange(opt.id)}
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.5,
              px: 1.125,
              py: 0.5,
              borderRadius: 0.875,
              typography: "s3",
              fontWeight: active ? 500 : 400,
              color: active ? "text.primary" : "text.secondary",
              bgcolor: active ? "background.paper" : "transparent",
              border: "1px solid",
              borderColor: active ? "divider" : "transparent",
              transition: "background-color 140ms ease, color 140ms ease",
              "&:hover": { color: "text.primary" },
              "&:focus-visible": FOCUS,
            }}
          >
            <GatewayIcon name={opt.icon} size={14} aria-hidden />
            <span>{opt.text}</span>
          </ButtonBase>
        );
      })}
    </Box>
  );
}

LayoutModeToggle.propTypes = {
  layout: PropTypes.oneOf(["grid", "list"]),
  onLayoutChange: PropTypes.func,
};

const SORT_OPTIONS = [
  { id: "popular", label: "Popular" },
  { id: "tools", label: "Most Tools" },
  { id: "az", label: "A–Z" },
];

export default function IntegrationsFilterBar({
  filters,
  onChange,
  connectedCount,
  needsSignInCount,
  authOptions,
  categories = CATEGORIES,
  canConnect = false,
  countText = "",
  tierShared = false,
  countAnnouncement,
  containerRef,
  layout = "grid",
  onLayoutChange,
  onClearFilters,
  scopeFilter = "all",
  onScopeFilterChange,
  scopeCounts,
  hideCategoryRow = false,
  sortMode = null,
  onSortChange,
  onAddCustomMcp,
}) {
  const set = (patch) => onChange({ ...filters, ...patch });
  const searchInput = useRef(null);
  const [categoryAnchor, setCategoryAnchor] = useState(null);
  const pinned = PINNED.map((id) =>
    categories.find((option) => option.id === id),
  ).filter(Boolean);
  const more = categories.filter(({ id }) => !PINNED.includes(id));
  const selectedMore = more.find(({ id }) => filters.category === id);
  const availabilityOptions = canConnect ? AVAILABILITY : AVAILABILITY.slice(1);
  const focusSearch = () => searchInput.current?.focus();

  // Cmd/Ctrl+K focuses search cleanly like Composio Connect.
  useEffect(() => {
    const onKeyDown = (event) => {
      if (
        (event.metaKey || event.ctrlKey) &&
        !event.altKey &&
        String(event.key || "").toLowerCase() === "k"
      ) {
        event.preventDefault();
        searchInput.current?.focus();
        searchInput.current?.select?.();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const hasActiveFilter = Boolean(
    filters.search?.trim() ||
      filters.category ||
      filters.auth ||
      filters.availability ||
      filters.view !== "all" ||
      scopeFilter !== "all",
  );

  return (
    <Box
      ref={containerRef}
      role="search"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5, minWidth: 0 }}
    >
      {/* Top control bar: search + segmented view + facets */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1.25,
          minWidth: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 1.25,
            flex: "1 1 auto",
            minWidth: 0,
          }}
        >
          <Box
            component="form"
            onSubmit={(event) => {
              event.preventDefault();
              focusSearch();
            }}
            sx={{
              display: "flex",
              alignItems: "center",
              minWidth: 0,
              maxWidth: "100%",
              // Grows to fill the row, so the row reaches the toolbar's
              // right edge like the rows above and below it.
              flex: { xs: "1 1 100%", sm: "1 1 280px" },
            }}
          >
            <TextField
              size="small"
              type="text"
              value={filters.search}
              onChange={(event) => set({ search: event.target.value })}
              inputRef={searchInput}
              inputProps={{ "aria-label": "Search apps" }}
              placeholder="Search connectors and tools"
              InputProps={{
                startAdornment: (
                  <IconButton
                    type="submit"
                    aria-label="Search apps"
                    edge="start"
                    sx={{
                      ...ADORNMENT,
                      ml: -1,
                      mr: 0.25,
                      color: "text.tertiary",
                      "&:hover": {
                        bgcolor: "transparent",
                        color: "text.primary",
                      },
                    }}
                  >
                    <Iconify icon="solar:magnifer-linear" width={14} />
                  </IconButton>
                ),
                endAdornment: filters.search ? (
                  <IconButton
                    aria-label="Clear search"
                    onMouseDown={(event) => event.preventDefault()}
                    onClick={() => {
                      set({ search: "" });
                      focusSearch();
                    }}
                    sx={{
                      ...ADORNMENT,
                      mr: -1,
                    }}
                  >
                    <Iconify icon="solar:close-circle-linear" width={15} />
                  </IconButton>
                ) : (
                  <Box
                    component="kbd"
                    aria-hidden="true"
                    sx={{
                      px: 0.75,
                      py: 0.2,
                      borderRadius: 0.75,
                      border: "1px solid",
                      borderColor: "divider",
                      bgcolor: "background.neutral",
                      color: "text.secondary",
                      typography: "s3",
                      fontFamily: "inherit",
                      whiteSpace: "nowrap",
                      pointerEvents: "none",
                    }}
                  >
                    ⌘K
                  </Box>
                ),
              }}
              sx={{
                ...FIELD,
                flex: "1 1 auto",
                "& .MuiOutlinedInput-root": {
                  minHeight: ROW_HEIGHT,
                  borderRadius: 1.25,
                  bgcolor: "background.paper",
                },
                "& input": {
                  minWidth: 0,
                  minHeight: ROW_HEIGHT,
                  py: 0,
                  textOverflow: "ellipsis",
                },
                "& input::placeholder": { color: "text.secondary", opacity: 1 },
              }}
            />
          </Box>
          <ToggleButtonGroup
            exclusive
            size="small"
            value={filters.view}
            onChange={(_, view) => view && set({ view })}
            aria-label="Show"
            sx={{
              display: "flex",
              flexWrap: "wrap",
              maxWidth: "100%",
              my: "-2px",
              "& .MuiToggleButton-root": VIEW_BUTTON,
            }}
          >
            <ToggleButton value="all">All</ToggleButton>
            <ToggleButton value="connected">
              Connected ({connectedCount})
            </ToggleButton>
            {needsSignInCount !== undefined && (
              <ToggleButton value="needs-sign-in">
                Needs sign-in ({needsSignInCount})
              </ToggleButton>
            )}
          </ToggleButtonGroup>
          <Facet
            name="Availability"
            options={availabilityOptions}
            value={filters.availability}
            onChange={(availability) => set({ availability })}
          />
          <Facet
            name="Auth"
            options={authOptions}
            value={filters.auth}
            onChange={(auth) => set({ auth })}
          />
          {typeof onAddCustomMcp === "function" && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              data-testid="filter-bar-add-custom-mcp-btn"
              startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
              onClick={onAddCustomMcp}
              sx={{ whiteSpace: "nowrap", flexShrink: 0 }}
            >
              Add Custom MCP
            </Button>
          )}
        </Box>
      </Box>

      {/* Auth-mode filter pills: All | Instant Managed | 1-Click OAuth | API Key */}
      <Box
        role="group"
        aria-label="Auth mode"
        data-testid="auth-mode-filter-bar"
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 0.75,
        }}
      >
        <Typography
          typography="s3"
          color="text.secondary"
          fontWeight={500}
          sx={{ mr: 0.5 }}
        >
          Auth
        </Typography>
        {[
          { id: null, label: "All" },
          { id: "managed_vendor", label: "Instant managed" },
          { id: "oauth", label: "1-click OAuth" },
          { id: "byo_oauth", label: "Bring your own OAuth app" },
          { id: "api_key", label: "API Key" },
        ]
          .filter(
            (item) =>
              item.id === null ||
              filters.auth === item.id ||
              (authOptions || []).some((opt) => opt.id === item.id),
          )
          .map((item) => {
            const selected = (filters.auth || null) === item.id;
            return (
              <CategoryPill
                key={item.id ?? "all"}
                label={item.label}
                selected={selected}
                onClick={() =>
                  set({
                    auth: item.id === null ? null : selected ? null : item.id,
                  })
                }
              />
            );
          })}
      </Box>

      {/* Modern pill category filter strip (hidden when desktop left rail owns Categories) */}
      {!hideCategoryRow && (
      <Box
        role="group"
        aria-label="Category"
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 0.75,
        }}
      >
        <Typography
          typography="s3"
          color="text.secondary"
          fontWeight={500}
          sx={{ mr: 0.5 }}
        >
          Category
        </Typography>
        <CategoryPill
          label="All"
          selected={!filters.category}
          onClick={() => set({ category: null })}
        />
        {[...pinned, ...(selectedMore ? [selectedMore] : [])].map(
          ({ id, label }) => (
            <CategoryPill
              key={id}
              label={label}
              selected={filters.category === id}
              onClick={() =>
                set({ category: filters.category === id ? null : id })
              }
            />
          ),
        )}
        {more.length > 0 && (
          <>
            <ButtonBase
              type="button"
              aria-haspopup="menu"
              aria-expanded={Boolean(categoryAnchor)}
              onClick={(event) => setCategoryAnchor(event.currentTarget)}
              sx={(theme) => ({
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
                px: 1.5,
                py: 0.625,
                minHeight: "32px",
                borderRadius: "9999px",
                // The same solid hairline pill as the categories beside it,
                // with a chevron for its menu.
                border: "1px solid",
                borderColor: categoryAnchor ? "border.strong" : "divider",
                bgcolor: categoryAnchor ? pillHover(theme) : pillSurface(theme),
                color: categoryAnchor ? "text.primary" : "text.secondary",
                typography: "s2",
                fontWeight: 400,
                whiteSpace: "nowrap",
                transition:
                  "background-color 140ms ease, border-color 140ms ease, color 140ms ease",
                "&:hover": {
                  bgcolor: pillHover(theme),
                  borderColor: "border.strong",
                  color: "text.primary",
                },
                "&:focus-visible": FOCUS,
              })}
            >
              <span>More categories</span>
              <GatewayIcon
                name={categoryAnchor ? "chevronUp" : "chevronDown"}
                size={14}
                aria-hidden
              />
            </ButtonBase>
            <Menu
              anchorEl={categoryAnchor}
              open={Boolean(categoryAnchor)}
              onClose={() => setCategoryAnchor(null)}
              {...MENU}
            >
              {more.map(({ id, label }) => (
                <MenuItem
                  key={id}
                  selected={filters.category === id}
                  sx={MENU_OPTION}
                  onClick={() => {
                    set({ category: id });
                    setCategoryAnchor(null);
                  }}
                >
                  {label}
                </MenuItem>
              ))}
            </Menu>
          </>
        )}
      </Box>
      )}

      {/* Scope filter pill bar for connected apps (hidden when sidebar rail shows scope) */}
      {!hideCategoryRow && connectedCount > 0 && onScopeFilterChange && (
        <Box
          role="group"
          aria-label="Connection scope"
          data-testid="connection-scope-filter-bar"
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 0.75,
          }}
        >
          <Typography
            typography="s3"
            color="text.secondary"
            fontWeight={500}
            sx={{ mr: 0.5 }}
          >
            Scope
          </Typography>
          {[
            {
              id: "all",
              label: `All (${scopeCounts?.all ?? connectedCount})`,
            },
            {
              id: "personal",
              label: `Personal (${scopeCounts?.personal ?? 0})`,
            },
            {
              id: "workspace",
              label: `Workspace (${scopeCounts?.workspace ?? 0})`,
            },
          ].map((item) => (
            <CategoryPill
              key={item.id}
              label={item.label}
              selected={scopeFilter === item.id}
              onClick={() => onScopeFilterChange(item.id)}
            />
          ))}
        </Box>
      )}

      {/* Results meta bar + layout toggle */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
          pt: 0.25,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.25,
            flexWrap: "wrap",
          }}
        >
          <Typography
            typography="s2"
            color="text.secondary"
            role="status"
            aria-live="polite"
            data-testid="integrations-count"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {countAnnouncement ? (
              <>
                <span aria-hidden="true">{countText}</span>
                <Box component="span" sx={visuallyHidden}>
                  {countAnnouncement}
                </Box>
              </>
            ) : (
              countText
            )}
          </Typography>
          {hasActiveFilter && onClearFilters && (
            <Button
              variant="outlined"
              size="small"
              onClick={onClearFilters}
              sx={{ "&:focus-visible": FOCUS }}
            >
              Reset filters
            </Button>
          )}
        </Box>
        <Box
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "nowrap",
            flexShrink: 0,
          }}
        >
          {sortMode && typeof onSortChange === "function" && (
            <TextField
              select
              size="small"
              value={sortMode}
              onChange={(event) => onSortChange(event.target.value)}
              SelectProps={{
                renderValue: (id) =>
                  `Sort: ${SORT_OPTIONS.find((opt) => opt.id === id)?.label ?? "Popular"}`,
                SelectDisplayProps: {
                  "aria-label": "Sort connectors",
                  "data-testid": "connectors-sort-select",
                },
                MenuProps: MENU,
              }}
              sx={{
                ...FIELD,
                minWidth: 144,
                width: "auto",
                flexShrink: 0,
              }}
            >
              {SORT_OPTIONS.map((opt) => (
                <MenuItem key={opt.id} value={opt.id} sx={MENU_OPTION}>
                  {opt.label}
                </MenuItem>
              ))}
            </TextField>
          )}
          <LayoutModeToggle layout={layout} onLayoutChange={onLayoutChange} />
        </Box>
      </Box>

      {tierShared && (
        <Box sx={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
          <Typography typography="s2" color="text.secondary">
            All shown apps are not reviewed.
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Future AGI has not reviewed how these apps work with agents.
          </Typography>
        </Box>
      )}
    </Box>
  );
}

IntegrationsFilterBar.propTypes = {
  filters: PropTypes.shape({
    view: PropTypes.oneOf(["all", "connected", "needs-sign-in"]).isRequired,
    search: PropTypes.string.isRequired,
    category: PropTypes.string,
    auth: PropTypes.string,
    availability: PropTypes.string,
  }).isRequired,
  onChange: PropTypes.func.isRequired,
  connectedCount: PropTypes.number.isRequired,
  needsSignInCount: PropTypes.number,
  authOptions: OPTIONS.isRequired,
  categories: OPTIONS,
  canConnect: PropTypes.bool,
  searchPrimary: PropTypes.bool,
  countText: PropTypes.string,
  tierShared: PropTypes.bool,
  countAnnouncement: PropTypes.string,
  containerRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
  layout: PropTypes.oneOf(["grid", "list"]),
  onLayoutChange: PropTypes.func,
  onClearFilters: PropTypes.func,
  scopeFilter: PropTypes.oneOf(["all", "personal", "workspace"]),
  onScopeFilterChange: PropTypes.func,
  scopeCounts: PropTypes.shape({
    all: PropTypes.number,
    personal: PropTypes.number,
    workspace: PropTypes.number,
  }),
  hideCategoryRow: PropTypes.bool,
  sortMode: PropTypes.oneOf(["popular", "tools", "az"]),
  onSortChange: PropTypes.func,
  onAddCustomMcp: PropTypes.func,
};
