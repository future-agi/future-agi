import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Button,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SelectionBar from "src/components/selection-bar/SelectionBar";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";

const DEFAULT_ACTIONS = [
  {
    id: "dataset",
    label: "Move to dataset",
    icon: "solar:move-to-folder-linear",
  },
  {
    id: "tags",
    label: "Add tags",
    icon: "solar:tag-linear",
  },
  {
    id: "annotation-queue",
    label: "Add to annotation queue",
    icon: "solar:clipboard-list-linear",
  },
  {
    id: "compare",
    label: "Compare traces",
    icon: "solar:columns-2-linear",
    requiresExactCount: 2,
    prominent: true,
  },
  {
    id: "annotate",
    label: "Annotate",
    icon: "solar:pen-new-square-linear",
    requiresSingle: true,
  },
];

// The actions that write, which the server refuses a Viewer.
const VIEWER_OFF_ACTIONS = {
  dataset: "move rows to a dataset",
  tags: "add tags",
  "annotation-queue": "add to an annotation queue",
};

const BulkActionsBar = ({
  selectedCount,
  onClearSelection,
  onAction,
  isSimulator,
  actions = DEFAULT_ACTIONS,
  allMatching = false,
  selectedCountIsLowerBound = false,
}) => {
  const [menuOpen, setMenuOpen] = useState(false);
  const anchorRef = useRef(null);
  const isViewer = !useCanStartRuns();

  if (selectedCount <= 0) return null;

  const visibleActions = actions
    .filter(
      (a) =>
        (!a.simulatorOnly || isSimulator) &&
        (!a.requiresSingle ||
          (!selectedCountIsLowerBound &&
            !allMatching &&
            selectedCount === 1)) &&
        (a.requiresExactCount == null ||
          (!selectedCountIsLowerBound &&
            !allMatching &&
            selectedCount === a.requiresExactCount)),
    )
    .map((a) =>
      isViewer && VIEWER_OFF_ACTIONS[a.id]
        ? {
            ...a,
            disabled: true,
            disabledReason: viewerCant(VIEWER_OFF_ACTIONS[a.id]),
          }
        : a,
    );

  const formattedCount = `${selectedCountIsLowerBound ? "≥" : ""}${selectedCount.toLocaleString()}`;

  const label = allMatching
    ? selectedCountIsLowerBound
      ? `All matching filter (${formattedCount})`
      : `All ${formattedCount} matching filter`
    : `${formattedCount} selected`;

  const menu = (
    <>
      <Button
        ref={anchorRef}
        size="small"
        variant="text"
        color="inherit"
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
        onClick={() => setMenuOpen(true)}
        sx={{ color: "text.secondary", "&:hover": { color: "text.primary" } }}
      >
        Actions
      </Button>

      <Menu
        open={menuOpen}
        anchorEl={anchorRef.current}
        onClose={() => setMenuOpen(false)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: { sx: { minWidth: 240, mt: 0.5 } },
        }}
        // Arrow keys reach disabled items, so their reason can be read.
        MenuListProps={{ disabledItemsFocusable: true }}
      >
        {visibleActions.map((action) => {
          const disabled = Boolean(action.disabled);
          // A disabled item stays focusable (aria-disabled, not the MUI
          // `disabled` prop, which also blocks pointer events) and does
          // nothing on click or Enter.
          const item = (
            <MenuItem
              key={action.id}
              aria-disabled={disabled ? "true" : undefined}
              disableRipple={disabled}
              onClick={() => {
                if (disabled) return;
                setMenuOpen(false);
                onAction(action.id, { currentTarget: anchorRef.current });
              }}
              dense
              sx={
                disabled
                  ? {
                      opacity: (theme) => theme.palette.action.disabledOpacity,
                      cursor: "default",
                      "&:hover": { backgroundColor: "transparent" },
                    }
                  : undefined
              }
            >
              <ListItemIcon>
                <Iconify icon={action.icon} width={14} />
              </ListItemIcon>
              <ListItemText
                primaryTypographyProps={{ variant: "body2", fontSize: 11 }}
              >
                {action.label}
              </ListItemText>
            </MenuItem>
          );

          // An optional one-line hint on an enabled action (`tooltip`).
          if (!disabled && action.tooltip)
            return (
              <Tooltip
                key={action.id}
                title={action.tooltip}
                placement="left"
                describeChild
              >
                {item}
              </Tooltip>
            );
          if (!disabled || !action.disabledReason) return item;

          // No wrapper element: the item stays a direct child of the menu
          // list, so keyboard focus reaches it and shows the reason.
          return (
            <Tooltip
              key={action.id}
              title={action.disabledReason}
              placement="left"
              describeChild
            >
              {item}
            </Tooltip>
          );
        })}
      </Menu>
    </>
  );

  const prominentActions = visibleActions
    .filter((action) => action.prominent && !action.disabled)
    .map((action) => ({
      label: action.label,
      node: (
        <Button
          key={action.id}
          size="small"
          variant="outlined"
          color="inherit"
          data-testid={`bulk-action-${action.id}`}
          startIcon={<Iconify icon={action.icon} width={16} />}
          onClick={(event) =>
            onAction(action.id, { currentTarget: event.currentTarget })
          }
          sx={{
            color: "text.primary",
            borderColor: "divider",
            whiteSpace: "nowrap",
          }}
        >
          {action.label}
        </Button>
      ),
    }));

  return (
    <SelectionBar
      count={selectedCount}
      label={label}
      actions={[...prominentActions, { label: "Actions", node: menu }]}
      onCancel={onClearSelection}
    />
  );
};

BulkActionsBar.propTypes = {
  selectedCount: PropTypes.number.isRequired,
  onClearSelection: PropTypes.func.isRequired,
  onAction: PropTypes.func.isRequired,
  isSimulator: PropTypes.bool,
  actions: PropTypes.array,
  allMatching: PropTypes.bool,
  selectedCountIsLowerBound: PropTypes.bool,
};

export default React.memo(BulkActionsBar);
