import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { ACTION_BUTTON_PROPS, ACTION_BUTTON_SX } from "./queryUiConfig";

// A diagnostic ATQL answer: a span tree, trajectory diff or voice report.
// TrajectDB lays it out in fixed-width columns, so lines never wrap.
export default function QueryTextResult({ text }) {
  return (
    <Stack spacing={1}>
      <Button
        {...ACTION_BUTTON_PROPS}
        sx={{ ...ACTION_BUTTON_SX, alignSelf: "flex-end" }}
        startIcon={<Iconify icon="solar:copy-linear" />}
        onClick={async () =>
          (await copyToClipboard(text))
            ? enqueueSnackbar("Result copied", { variant: "success" })
            : enqueueSnackbar("Clipboard unavailable. Select the text to copy.")
        }
      >
        Copy text
      </Button>
      <Box
        component="pre"
        role="region"
        aria-label="ATQL text result"
        // The region scrolls, so the keyboard needs to reach it.
        tabIndex={0}
        sx={{
          m: 0,
          p: 1.5,
          maxHeight: 440,
          overflow: "auto",
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.neutral",
          color: "text.primary",
          typography: "s2",
          fontFamily: "monospace",
          whiteSpace: "pre",
        }}
      >
        {text}
      </Box>
    </Stack>
  );
}
QueryTextResult.propTypes = { text: PropTypes.string.isRequired };
