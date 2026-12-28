import React, { useCallback } from "react";
import Button from "@mui/material/Button";
import { useSnackbar } from "notistack";
import { useNavigate } from "react-router-dom";

/** Long enough to read a sentence or two and to reach the button. */
const SHOW_MS = 20_000;

/** A notice with a button that leads somewhere: `notify(text, { link, to })`. */
export default function useLinkNotice() {
  const { enqueueSnackbar, closeSnackbar } = useSnackbar();
  const navigate = useNavigate();
  return useCallback(
    (text, { link, to, variant }) =>
      enqueueSnackbar(text, {
        variant,
        autoHideDuration: SHOW_MS,
        action: (key) => (
          <Button
            size="small"
            color="inherit"
            onClick={() => {
              closeSnackbar(key);
              navigate(to);
            }}
            sx={{ flexShrink: 0 }}
          >
            {link}
          </Button>
        ),
      }),
    [enqueueSnackbar, closeSnackbar, navigate],
  );
}
