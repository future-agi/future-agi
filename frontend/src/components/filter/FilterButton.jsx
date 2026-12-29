/**
 * FilterButton — the Filter trigger from the design system: a small secondary
 * button with the filter icon, a count of active filters and a pressed state
 * while the panel is open. Renders the panel too, anchored to itself, unless
 * the caller passes `open` / `onOpenChange` to control it.
 *
 * `appearance="pill"` draws the trigger as Observe > Tracing's Filter pill
 * (see FilterTrigger); the default is the design-system button above.
 * `triggerRef` (optional, a ref object or callback) also receives the trigger
 * button, for a screen that moves focus to it. The other props go to
 * FilterPanel.
 */
import PropTypes from "prop-types";
import React, { useCallback, useState } from "react";
import FilterPanel from "./FilterPanel";
import FilterTrigger from "./FilterTrigger";
import { countActiveFilters } from "./fieldSchema";

const FilterButton = ({
  fields,
  value,
  onChange,
  count,
  label = "Filter",
  appearance = "default",
  open: controlledOpen,
  onOpenChange,
  triggerRef,
  sx,
  ...panelProps
}) => {
  const [buttonEl, setButtonEl] = useState(null);
  const [innerOpen, setInnerOpen] = useState(false);
  const isControlled = controlledOpen !== undefined;
  const open = isControlled ? controlledOpen : innerOpen;
  const total = count ?? countActiveFilters(value);
  // The trigger anchors the panel; the caller's ref, if any, gets it too.
  // Stable while triggerRef is, so the anchor is not reset on every render.
  const setTrigger = useCallback(
    (node) => {
      setButtonEl(node);
      if (typeof triggerRef === "function") triggerRef(node);
      else if (triggerRef) triggerRef.current = node;
    },
    [triggerRef],
  );

  const setOpen = useCallback(
    (next) => {
      if (!isControlled) setInnerOpen(next);
      onOpenChange?.(next);
    },
    [isControlled, onOpenChange],
  );
  const handleClick = useCallback(() => setOpen(!open), [open, setOpen]);
  const handleClose = useCallback(() => setOpen(false), [setOpen]);

  return (
    <>
      <FilterTrigger
        ref={setTrigger}
        count={total}
        open={open}
        label={label}
        appearance={appearance}
        onClick={handleClick}
        sx={sx}
      />
      <FilterPanel
        anchorEl={buttonEl}
        open={open && Boolean(buttonEl)}
        onClose={handleClose}
        fields={fields}
        value={value}
        onChange={onChange}
        {...panelProps}
      />
    </>
  );
};

FilterButton.propTypes = {
  fields: PropTypes.array.isRequired,
  value: PropTypes.array,
  onChange: PropTypes.func.isRequired,
  count: PropTypes.number,
  label: PropTypes.string,
  appearance: PropTypes.oneOf(["default", "pill"]),
  open: PropTypes.bool,
  onOpenChange: PropTypes.func,
  triggerRef: PropTypes.oneOfType([
    PropTypes.func,
    PropTypes.shape({ current: PropTypes.any }),
  ]),
  sx: PropTypes.object,
};

export default FilterButton;
