import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { ButtonBase, InputBase, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

// Shared pieces of the workspace and organization lists in the switcher menu
// (SHELL-CONTRACT-1122 sections 3 and 4): one-line rows with 11px text,
// the current item filled with a check at the right, the person's role in
// 10px muted text, and a search box once a list holds more than 8 items.

export const SEARCH_THRESHOLD = 8;
export const ROW_HEIGHT = 28;
export const NARROW_SWITCHER_QUERY = "(max-width:639.95px)";
export const rowHeightSx = {
  height: ROW_HEIGHT,
  [`@media ${NARROW_SWITCHER_QUERY}`]: { height: 44 },
};

// Auxiliary controls use the same narrow-screen touch target without changing
// the pinned 44px height of the switcher rows.
export const touchTargetSx = {
  "@media (max-width:639.95px) and (pointer: coarse)": { minHeight: 44 },
};

// Roles arrive as "Owner", "Admin", "Member", "Operator", "Viewer", as the
// workspace DB values ("workspace_admin") or as the list's display strings
// ("Workspace Admin"). Show the person's role in sentence case; anything else
// is omitted rather than printed raw.
const ROLE_LABELS = {
  owner: "Owner",
  admin: "Admin",
  member: "Member",
  operator: "Operator",
  viewer: "Viewer",
};

export function formatRole(role) {
  if (typeof role !== "string") return null;
  const key = role
    .trim()
    .toLowerCase()
    .replace(/^workspace[\s_]+/, "");
  return ROLE_LABELS[key] || null;
}

export function filterByName(items, query, getName) {
  const needle = query.trim().toLowerCase();
  if (!needle) return items;
  return items.filter((item) =>
    String(getName(item) || "")
      .toLowerCase()
      .includes(needle),
  );
}

export const rowTextSx = {
  fontSize: 11,
  lineHeight: "16px",
  fontWeight: 400,
  color: "text.primary",
};

export const roleTextSx = {
  fontSize: 10,
  lineHeight: "14px",
  fontWeight: 400,
  color: "text.tertiary",
  flexShrink: 0,
};

export const RoleText = ({ id, children }) =>
  children ? (
    <Typography id={id} component="span" sx={roleTextSx}>
      {children}
    </Typography>
  ) : null;

RoleText.propTypes = {
  id: PropTypes.string,
  children: PropTypes.node,
};

// Panel look for a submenu list: 240px, same radius, border, shadow and
// 4px padding as the menu it opens from.
export const listPanelSx = {
  backgroundColor: "background.paper",
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "8px",
  boxShadow: (theme) => theme.customShadows?.dropdown,
  p: 0.5,
  width: 240,
  maxWidth: "calc(100vw - 32px)",
  display: "flex",
  flexDirection: "column",
  gap: 0.5,
  [`@media ${NARROW_SWITCHER_QUERY}`]: { width: "100%" },
};

export const listScrollSx = {
  display: "flex",
  flexDirection: "column",
  gap: 0,
  maxHeight: ROW_HEIGHT * 8,
  overflowY: "auto",
};

export function SwitcherRow({ name, role, current, disabled, onClick }) {
  const roleId = useId();
  const roleLabel = formatRole(role);
  return (
    <ButtonBase
      disabled={disabled}
      aria-pressed={current}
      aria-label={name}
      aria-describedby={roleLabel ? roleId : undefined}
      onClick={onClick}
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "flex-start",
        gap: 1,
        ...rowHeightSx,
        flexShrink: 0,
        px: 1,
        width: "100%",
        textAlign: "left",
        borderRadius: "6px",
        cursor: disabled ? "wait" : "pointer",
        backgroundColor: current ? "action.selected" : "transparent",
        opacity: disabled ? 0.6 : 1,
        "&:hover, &:focus-visible": { backgroundColor: "action.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "primary.main",
        },
      }}
    >
      <Typography
        component="span"
        noWrap
        title={name}
        sx={{ ...rowTextSx, flex: 1, minWidth: 0, fontWeight: 500 }}
      >
        {name}
      </Typography>
      <RoleText id={roleId}>{roleLabel}</RoleText>
      {current && (
        <Iconify
          icon="solar:check-linear"
          sx={{ width: 14, height: 14, color: "primary.main", flexShrink: 0 }}
        />
      )}
    </ButtonBase>
  );
}

SwitcherRow.propTypes = {
  name: PropTypes.string.isRequired,
  role: PropTypes.string,
  current: PropTypes.bool,
  disabled: PropTypes.bool,
  onClick: PropTypes.func,
};

export function SwitcherSearch({ label, value, onChange }) {
  return (
    <InputBase
      value={value}
      onChange={(event) => onChange(event.target.value)}
      placeholder={label}
      inputProps={{ "aria-label": label }}
      startAdornment={
        <Iconify
          icon="solar:magnifier-linear"
          sx={{ width: 14, height: 14, color: "text.disabled", mr: 1 }}
        />
      }
      sx={{
        ...rowHeightSx,
        flexShrink: 0,
        px: 1,
        fontSize: 12,
        borderRadius: "6px",
        border: "1px solid",
        borderColor: "divider",
        "&.Mui-focused": { borderColor: "primary.main" },
      }}
    />
  );
}

SwitcherSearch.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
};

export function NoMatches() {
  return (
    <Typography sx={{ ...rowTextSx, color: "text.tertiary", px: 1, py: 0.5 }}>
      No matches
    </Typography>
  );
}

// A list of more than SEARCH_THRESHOLD items gets a search box; the query
// lives with the list and resets when the submenu closes.
export function useListSearch(items, getName) {
  const [query, setQuery] = useState("");
  const showSearch = items.length > SEARCH_THRESHOLD;
  const visible = showSearch ? filterByName(items, query, getName) : items;
  return { query, setQuery, showSearch, visible };
}
