import React, { lazy, Suspense, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { filterConfigFor } from "src/sections/projects/observeFilterConfig";

const TraceFilterPanel = lazy(
  () => import("src/sections/projects/LLMTracing/TraceFilterPanel"),
);
const style = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "6px",
  minHeight: 28,
  gap: 0.75,
  px: 1,
  maxWidth: "100%",
  typography: "s1",
  "&:hover": { bgcolor: "action.hover" },
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
};

export function Choice({ label, value, options, onSelect, icon }) {
  const [anchor, setAnchor] = useState(null);
  const selected = options.find((item) => item.id === value) ?? options[0];
  return (
    <>
      <ButtonBase
        sx={style}
        aria-label={`${label}: ${selected.label}`}
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        {icon ? (
          <Iconify icon={icon} width={15} />
        ) : (
          <Box
            component="span"
            color="text.secondary"
            sx={{ whiteSpace: "nowrap" }}
          >
            {label}
          </Box>
        )}
        <Typography
          component="span"
          variant="s1"
          noWrap
          sx={{ fontWeight: 500 }}
        >
          {selected.label}
        </Typography>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={12}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
      </ButtonBase>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{ "aria-label": label }}
      >
        {options.map((o) => (
          <MenuItem
            key={o.id}
            selected={o.id === selected.id}
            disabled={o.disabled}
            title={o.hint ?? o.description}
            onClick={() => {
              setAnchor(null);
              onSelect(o.id);
            }}
          >
            <Box
              sx={{
                maxWidth: 280,
                whiteSpace: "normal",
                overflowWrap: "anywhere",
              }}
            >
              {o.label}
              {o.detail && (
                <Typography
                  variant="s3"
                  color="text.secondary"
                  component="div"
                >
                  {o.detail}
                </Typography>
              )}
            </Box>
            {o.count != null && (
              <Box
                sx={{
                  ml: "auto",
                  pl: 3,
                  color: "text.secondary",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {o.count}
              </Box>
            )}
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
Choice.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string,
  options: PropTypes.array.isRequired,
  onSelect: PropTypes.func.isRequired,
  icon: PropTypes.string,
};

export function ScopeFilter({ projectId, rows, onApply, unit = "sessions" }) {
  const [anchor, setAnchor] = useState(null);
  return (
    <Stack direction="row" alignItems="center" gap={0.5}>
      <ButtonBase
        sx={style}
        onClick={(event) => setAnchor(event.currentTarget)}
        aria-expanded={Boolean(anchor)}
      >
        <Iconify icon="solar:filter-linear" width={16} /> Filter
        {rows.length ? ` · ${rows.length}` : ""}
      </ButtonBase>
      {rows.length > 0 && (
        <ButtonBase
          aria-label="Clear filters"
          onClick={() => onApply([])}
          sx={{ p: 0.5 }}
        >
          <Iconify icon="solar:close-linear" width={14} />
        </ButtonBase>
      )}
      {anchor && (
        <Suspense fallback={null}>
          <TraceFilterPanel
            {...filterConfigFor(unit)}
            anchorEl={anchor}
            open
            projectId={projectId}
            currentFilters={rows}
            onClose={() => setAnchor(null)}
            onApply={(next) => onApply(next ?? [])}
          />
        </Suspense>
      )}
    </Stack>
  );
}
ScopeFilter.propTypes = {
  unit: PropTypes.string,
  projectId: PropTypes.string.isRequired,
  rows: PropTypes.array.isRequired,
  onApply: PropTypes.func.isRequired,
};
