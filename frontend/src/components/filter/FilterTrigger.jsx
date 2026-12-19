/**
 * FilterTrigger — the Filter button on its own: small secondary button with
 * the filter icon, a count of active filters and a pressed state while the
 * panel is open. Use it where the panel renders elsewhere than the button;
 * otherwise use FilterButton, which renders both.
 *
 * `appearance="pill"` draws Observe > Tracing's Filter pill instead: the
 * toolbar pill, the word "Filter" only, a dot on the icon while filters are
 * set and a hover background while the panel is open. The count it no longer
 * shows goes into the button's name ("Filter, 2 active").
 */
import { Badge, Box, Button } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "src/components/iconify";
import { pillSx } from "src/sections/projects/LLMTracing/toolbarStyles";

const FilterTrigger = React.forwardRef(function FilterTrigger(
  {
    count = 0,
    open = false,
    label = "Filter",
    appearance = "default",
    onClick,
    sx,
    ...rest
  },
  ref,
) {
  if (appearance === "pill") {
    const icon = <Iconify icon="solar:filter-linear" width={14} />;
    // Like Tracing's pill (ObserveToolbar), this sets no colour. Every Button
    // defaults to color="inherit" (theme default props), so the theme's
    // !important outlined border and hover border apply here exactly as on
    // Tracing's pill, and pillSx's border colours do not take effect.
    return (
      <Button
        ref={ref}
        variant="outlined"
        size="small"
        onClick={onClick}
        aria-haspopup="dialog"
        aria-expanded={open}
        {...(count > 0 ? { "aria-label": `${label}, ${count} active` } : {})}
        startIcon={
          count > 0 ? (
            <Badge variant="dot" color="error" overlap="circular">
              {icon}
            </Badge>
          ) : (
            icon
          )
        }
        sx={{
          ...pillSx,
          flexShrink: 0,
          bgcolor: open ? "action.hover" : "background.paper",
          ...sx,
        }}
        {...rest}
      >
        {label}
      </Button>
    );
  }

  return (
    <Button
      ref={ref}
      variant="outlined"
      size="small"
      color="inherit"
      onClick={onClick}
      aria-haspopup="dialog"
      aria-expanded={open}
      startIcon={<Iconify icon="solar:filter-linear" width={14} />}
      sx={{
        flexShrink: 0,
        borderColor: "divider",
        color: "text.primary",
        bgcolor: open ? "action.selected" : "background.paper",
        "&:hover": { bgcolor: "action.hover", borderColor: "text.disabled" },
        ...sx,
      }}
      {...rest}
    >
      {label}
      {count > 0 && (
        <Box
          component="span"
          sx={{
            ml: 0.5,
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {count}
        </Box>
      )}
    </Button>
  );
});

FilterTrigger.propTypes = {
  count: PropTypes.number,
  open: PropTypes.bool,
  label: PropTypes.string,
  appearance: PropTypes.oneOf(["default", "pill"]),
  onClick: PropTypes.func,
  sx: PropTypes.object,
};

export default FilterTrigger;
