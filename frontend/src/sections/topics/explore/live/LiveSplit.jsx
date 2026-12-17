import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  PropertyPicker,
  useTraceFilterProperties,
} from "src/sections/projects/LLMTracing/TraceFilterPanel";
import {
  splitEligibility,
  toSplitProperty,
  SYSTEM_DIMS,
} from "../api/splitApi";
import { useLiveRead } from "./liveApi";

const field = (key) => ({
  key,
  type: "system",
  value_type: "string",
  label: key.replaceAll("_", " ").replace(/^./, (s) => s.toUpperCase()),
});
const eligible = (property) => splitEligibility(property).eligible;
const system = SYSTEM_DIMS.filter((k) => k !== "user_id").map(field);

// `prefix` names the control ("Split by"); the topic page's group cards
// pass none and name only the attribute, with no None and no clear.
export default function LiveSplit({
  scope,
  value,
  onSelect,
  prefix = "Split by",
  clearable = true,
  allowNone = true,
}) {
  const [anchor, setAnchor] = useState(null);
  const [catalog, setCatalog] = useState(false);
  const open = Boolean(anchor);
  const { project_id, lens, start, end, filters, measure } = scope;
  const suggestions = useLiveRead(
    "suggestions",
    { project_id, lens, start, end, filters, measure },
    open && !catalog,
  );
  const fields = useTraceFilterProperties(project_id, {
    enabled: open && catalog,
    sourceScope: "spans",
  });
  const close = () => {
    setAnchor(null);
    setCatalog(false);
  };
  const pick = (next) => {
    close();
    onSelect(next);
  };
  const suggested = suggestions.isError
    ? []
    : suggestions.data?.suggested ?? [];
  const label = value?.label || value?.key || "None";
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.5}
      sx={{ maxWidth: "100%" }}
    >
      <ButtonBase
        aria-label={`${prefix || "Attribute"}: ${label}`}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={(e) => setAnchor(e.currentTarget)}
        sx={{
          minHeight: 28,
          maxWidth: "100%",
          gap: 0.75,
          px: 1,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "6px",
          typography: "s1",
          "&:hover": { bgcolor: "action.hover" },
          "&.Mui-focusVisible": {
            outline: "2px solid",
            outlineColor: "border.focus",
          },
        }}
      >
        {prefix && (
          <Box
            component="span"
            color="text.secondary"
            sx={{ whiteSpace: "nowrap" }}
          >
            {prefix}
          </Box>
        )}
        <Typography
          variant="s1"
          component="span"
          noWrap
          sx={{ fontWeight: 500, maxWidth: 160 }}
        >
          {label}
        </Typography>
        <Iconify icon="solar:alt-arrow-down-linear" width={12} />
      </ButtonBase>
      {value && clearable && (
        <IconButton
          size="small"
          aria-label="Clear split"
          onClick={() => pick(null)}
        >
          <Iconify width={14} icon="solar:close-linear" />
        </IconButton>
      )}
      {open && !catalog && (
        <Menu
          anchorEl={anchor}
          open
          onClose={close}
          MenuListProps={{ "aria-label": prefix || "Attribute" }}
        >
          {allowNone && (
            <MenuItem selected={!value} onClick={() => pick(null)}>
              None
            </MenuItem>
          )}
          {suggested.length > 0 && (
            <Typography
              component="li"
              variant="s1"
              color="text.secondary"
              sx={{ px: 1.5, py: 1 }}
            >
              Largest differences
            </Typography>
          )}
          {suggested.slice(0, 3).map((p) => (
            <MenuItem key={p.key} onClick={() => pick(toSplitProperty(p))}>
              <Typography variant="s1" noWrap sx={{ maxWidth: 220 }}>
                {p.label || p.key}
              </Typography>
              <Box
                component="span"
                sx={{
                  ml: "auto",
                  pl: 2,
                  typography: "s1",
                  color: "text.secondary",
                }}
              >
                {p.gap_label}
              </Box>
            </MenuItem>
          ))}
          {system
            .filter((p) => !suggested.slice(0, 3).some((s) => s.key === p.key))
            .map((p) => (
              <MenuItem
                key={p.key}
                selected={value?.key === p.key}
                onClick={() => pick(p)}
              >
                {p.label}
              </MenuItem>
            ))}
          <MenuItem onClick={() => setCatalog(true)}>
            All span properties
          </MenuItem>
        </Menu>
      )}
      {open && catalog && (
        <PropertyPicker
          projectId={project_id}
          anchorEl={anchor}
          open
          onClose={close}
          source="spans"
          pickerSource="spans"
          properties={(fields.data ?? []).filter(eligible)}
          unifiedCatalogActive={fields.usesUnifiedCatalog}
          catalogLoading={fields.isLoading}
          catalogError={fields.isError}
          hasNextCatalogPage={fields.hasNextPage}
          isFetchingNextCatalogPage={fields.isFetchingNextPage}
          catalogNextPageError={fields.isFetchNextPageError}
          loadNextCatalogPage={fields.fetchNextPage}
          catalogContinuationKey={fields.continuationKey}
          catalogQueryProvenance={fields.queryProvenance}
          catalogCategoryCounts={fields.categoryCounts}
          catalogCategoryCountsExact={fields.categoryCountsExact}
          propertyFilter={eligible}
          onSelect={(property) => {
            if (eligible(property)) pick(toSplitProperty(property));
          }}
        />
      )}
    </Stack>
  );
}
LiveSplit.propTypes = {
  scope: PropTypes.object.isRequired,
  value: PropTypes.object,
  onSelect: PropTypes.func.isRequired,
  prefix: PropTypes.string,
  clearable: PropTypes.bool,
  allowNone: PropTypes.bool,
};
