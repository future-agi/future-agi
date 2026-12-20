import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Typography,
  Button,
  Menu,
  MenuItem,
  ListItemIcon,
  ListItemText,
  Divider,
  Checkbox,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import useIsTruncated from "src/hooks/useIsTruncated";
import {
  TRACE_COLUMNS,
  compactHiddenSx,
  defaultTraceColumns,
  GROUPINGS,
  neutralCheckboxSx,
  toolbarButtonSx,
} from "./traceTable.constants";

// Group-by axis picker.
export function TraceGroupByPicker({
  value,
  onChange,
  options = GROUPINGS,
  disabled = false,
}) {
  const [anchor, setAnchor] = useState(null);
  const current = options.find((g) => g.id === value) || options[0];
  return (
    <>
      <CustomTooltip
        show={!disabled}
        size="small"
        arrow
        title={`Group by · ${current.label}`}
      >
        <Button
          size="small"
          variant="outlined"
          disabled={disabled}
          onClick={(e) => setAnchor(e.currentTarget)}
          startIcon={
            <Iconify
              icon={current.icon}
              width={15}
              sx={{ color: "text.subtitle" }}
            />
          }
          endIcon={
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={12}
              sx={{ color: "text.subtitle" }}
            />
          }
          sx={toolbarButtonSx}
        >
          <Box component="span" sx={compactHiddenSx}>
            Group by
          </Box>
          <Box
            component="span"
            sx={{
              mx: 0.5,
              color: "text.subtitle",
              fontWeight: "fontWeightRegular",
              ...compactHiddenSx,
            }}
          >
            ·
          </Box>
          <Box component="span" sx={{ color: "text.subtitle" }}>
            {current.label}
          </Box>
        </Button>
      </CustomTooltip>
      <Menu anchorEl={anchor} open={!!anchor} onClose={() => setAnchor(null)}>
        {options.map((g) => (
          <MenuItem
            key={g.id}
            selected={g.id === value}
            onClick={() => {
              onChange(g.id);
              setAnchor(null);
            }}
            sx={{ py: 0.75, gap: 0.75 }}
          >
            <Iconify icon={g.icon} width={16} />
            <Typography sx={{ typography: "s2", flex: 1 }}>
              {g.label}
            </Typography>
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
TraceGroupByPicker.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  options: PropTypes.array,
  // While the data behind it loads.
  disabled: PropTypes.bool,
};

// The theme's icon slot (36px wide plus a 16px margin) leaves each label far
// from its checkbox; a checkbox-wide slot keeps the labels lined up.
const columnItemSx = {
  py: 0.5,
  "& .MuiListItemIcon-root": { minWidth: 28, mr: 1 },
};

// A column name on one line, cut off with an ellipsis; the full name shows on
// hover, only when it was cut.
function ColumnLabel({ label }) {
  const [ref, cut] = useIsTruncated(label);
  return (
    <CustomTooltip show={cut} title={label} placement="left" arrow>
      <ListItemText
        primary={label}
        primaryTypographyProps={{ typography: "s2", noWrap: true, ref }}
      />
    </CustomTooltip>
  );
}
ColumnLabel.propTypes = {
  label: PropTypes.string.isRequired,
};

const toggled = (set, key) => {
  const next = new Set(set);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  return next;
};

// Column-visibility picker, bucketed into sections in declaration order: the
// fixed columns, then one entry per evaluation the run has. Those come from the
// calls API, and an eval is shown unless the user turned it off. `columns` and
// `defaults` let a table offer its own fixed columns (run compare adds Status).
export function TraceColumnsPicker({
  value,
  onChange,
  hidden,
  evals = [],
  hiddenEvals = new Set(),
  onHiddenEvalsChange,
  columns = TRACE_COLUMNS,
  defaults = defaultTraceColumns,
  disabled = false,
}) {
  const offered = hidden ? columns.filter((c) => !hidden.has(c.key)) : columns;
  const [anchor, setAnchor] = useState(null);
  const shownCount =
    offered.filter((c) => value.has(c.key)).length +
    evals.filter((e) => !hiddenEvals.has(e.id)).length;
  const sections = offered
    .map((c) => ({
      key: c.key,
      label: c.label,
      group: c.group,
      checked: value.has(c.key),
      onToggle: () => onChange(toggled(value, c.key)),
    }))
    .concat(
      evals.map((e) => ({
        key: `eval:${e.id}`,
        label: e.name,
        group: "Evaluations",
        checked: !hiddenEvals.has(e.id),
        onToggle: () => onHiddenEvalsChange?.(toggled(hiddenEvals, e.id)),
      })),
    )
    .reduce((acc, c) => {
      const last = acc[acc.length - 1];
      if (last && last.name === c.group) last.items.push(c);
      else acc.push({ name: c.group, items: [c] });
      return acc;
    }, []);
  return (
    <>
      <CustomTooltip
        show={!disabled}
        size="small"
        arrow
        title={`Columns · ${shownCount}/${offered.length + evals.length}`}
      >
        <Button
          size="small"
          variant="outlined"
          disabled={disabled}
          onClick={(e) => setAnchor(e.currentTarget)}
          startIcon={
            <Iconify
              icon="solar:widget-4-linear"
              width={15}
              sx={{ color: "text.subtitle" }}
            />
          }
          endIcon={
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={12}
              sx={{ color: "text.subtitle" }}
            />
          }
          sx={toolbarButtonSx}
        >
          <Box component="span" sx={compactHiddenSx}>
            Columns
          </Box>
          <Box
            component="span"
            sx={{
              mx: 0.5,
              color: "text.subtitle",
              fontWeight: "fontWeightRegular",
              ...compactHiddenSx,
            }}
          >
            ·
          </Box>
          <Box component="span" sx={{ color: "text.subtitle" }}>
            {shownCount}/{offered.length + evals.length}
          </Box>
        </Button>
      </CustomTooltip>
      <Menu
        anchorEl={anchor}
        open={!!anchor}
        onClose={() => setAnchor(null)}
        // A run can carry many evaluations, some with long names: the list
        // scrolls rather than running the height of the window, and a long
        // name is cut off rather than stretching the menu across the table.
        slotProps={{
          paper: { sx: { minWidth: 240, maxWidth: 320, maxHeight: 420 } },
        }}
      >
        {sections.map((section, i) => [
          i > 0 && <Divider key={`div-${section.name}`} sx={{ my: 0.5 }} />,
          <Typography
            key={`h-${section.name}`}
            sx={{
              typography: "s3",
              fontWeight: 500,
              color: "text.subtitle",
              px: 2,
              py: 0.5,
              mt: i === 0 ? 0.5 : 0,
            }}
          >
            {section.name}
          </Typography>,
          ...section.items.map((c) => (
            <MenuItem key={c.key} onClick={c.onToggle} sx={columnItemSx}>
              <ListItemIcon>
                <Checkbox
                  size="small"
                  checked={c.checked}
                  sx={{ p: 0, ...neutralCheckboxSx }}
                />
              </ListItemIcon>
              <ColumnLabel label={c.label} />
            </MenuItem>
          )),
        ])}
        <Divider sx={{ my: 0.5 }} />
        <MenuItem
          onClick={() => {
            onChange(defaults());
            onHiddenEvalsChange?.(new Set());
          }}
          sx={columnItemSx}
        >
          <ListItemIcon>
            <Iconify icon="solar:restart-linear" width={16} />
          </ListItemIcon>
          <ListItemText
            primary="Reset to defaults"
            primaryTypographyProps={{ typography: "s2" }}
          />
        </MenuItem>
      </Menu>
    </>
  );
}
TraceColumnsPicker.propTypes = {
  value: PropTypes.instanceOf(Set).isRequired,
  onChange: PropTypes.func.isRequired,
  hidden: PropTypes.instanceOf(Set),
  evals: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  ),
  hiddenEvals: PropTypes.instanceOf(Set),
  onHiddenEvalsChange: PropTypes.func,
  columns: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string,
      label: PropTypes.string,
      group: PropTypes.string,
    }),
  ),
  defaults: PropTypes.func,
  disabled: PropTypes.bool,
};
