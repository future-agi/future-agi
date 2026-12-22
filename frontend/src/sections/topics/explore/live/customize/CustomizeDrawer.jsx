import React, { useId } from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";

// The side drawer every Customize step opens in (a new grouping, merge,
// split, your own topic, review, settings, history): a title with a line
// under it and a close ×, a body that scrolls, and a footer for its buttons.

const SIZES = { 480: "sm", 640: "md", 960: "lg" };

export default function CustomizeDrawer({
  open = true,
  title,
  subtitle,
  width = 640,
  onClose,
  footer,
  children,
  bodyRef,
}) {
  const titleId = useId();
  return (
    <SideDrawer
      open={open}
      onClose={onClose}
      size={SIZES[width] ?? "md"}
      PaperProps={{ "aria-labelledby": titleId }}
    >
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="flex-start"
          gap={1}
          sx={{ px: 2.5, py: 2, borderBottom: 1, borderColor: "divider" }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography id={titleId} variant="m1" component="h2">
              {title}
            </Typography>
            {subtitle && (
              <Typography variant="s1" color="text.secondary">
                {subtitle}
              </Typography>
            )}
          </Box>
          <IconButton size="small" aria-label="Close" onClick={onClose}>
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <Box ref={bodyRef} sx={{ flex: 1, overflowY: "auto", px: 2.5, py: 2 }}>
          {children}
        </Box>
        {footer && (
          <Stack
            direction="row"
            alignItems="center"
            gap={1}
            sx={{ px: 2.5, py: 1.5, borderTop: 1, borderColor: "divider" }}
          >
            {footer}
          </Stack>
        )}
      </Stack>
    </SideDrawer>
  );
}

CustomizeDrawer.propTypes = {
  open: PropTypes.bool,
  title: PropTypes.string.isRequired,
  subtitle: PropTypes.node,
  // 480, 640 or 960, as the design system's drawers are.
  width: PropTypes.oneOf([480, 640, 960]),
  onClose: PropTypes.func.isRequired,
  footer: PropTypes.node,
  children: PropTypes.node,
  bodyRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
};
