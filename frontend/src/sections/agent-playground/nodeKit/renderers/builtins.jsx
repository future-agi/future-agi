// Built-in run-output renderers. Each gets { value, port, Default }, where
// Default is the host's JSON view (used by "json" and as the fallback).
import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack } from "@mui/material";
import Iconify from "src/components/iconify";

const rendererPropTypes = {
  value: PropTypes.any,
  port: PropTypes.object,
  Default: PropTypes.elementType.isRequired,
};

const asText = (value) => {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
};

export function JsonRenderer({ value, Default }) {
  return <Default value={value} />;
}
JsonRenderer.propTypes = rendererPropTypes;

export function TextRenderer({ value }) {
  return (
    <Box
      sx={{
        height: "100%",
        padding: "4px 8px",
        whiteSpace: "pre-wrap",
        overflowY: "auto",
        wordBreak: "break-word",
        typography: "s2",
      }}
    >
      {asText(value)}
    </Box>
  );
}
TextRenderer.propTypes = rendererPropTypes;

export function CollapsedRenderer({ value, Default }) {
  const [open, setOpen] = useState(false);
  return (
    <Stack sx={{ height: "100%", px: 1, py: 0.5 }} spacing={0.5}>
      <Box>
        <Button
          size="small"
          variant="text"
          color="inherit"
          onClick={() => setOpen((v) => !v)}
          startIcon={
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={16}
            />
          }
        >
          {open ? "Hide value" : "Show value"}
        </Button>
      </Box>
      {open && <Default value={value} />}
    </Stack>
  );
}
CollapsedRenderer.propTypes = rendererPropTypes;
