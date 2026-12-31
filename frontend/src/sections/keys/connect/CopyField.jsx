import { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  FormHelperText,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { visuallyHidden } from "src/components/empty-state/useCopyCode";
import { dsSize } from "src/theme/ds-tokens";
import { copyToClipboard } from "src/utils/utils";

const COPIED_MS = 1500;

/**
 * A read-only value with a Copy button. `masked` is shown in place of the
 * value. When the browser refuses the copy, the full value is shown and
 * selected instead, so it can still be copied by hand.
 */
export default function CopyField({ label, value, masked }) {
  const id = useId();
  const inputRef = useRef(null);
  const timer = useRef(null);
  const [result, setResult] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const copied = result === "copied";
  const failed = result === "failed";

  useEffect(() => () => clearTimeout(timer.current), []);

  useEffect(() => {
    if (!failed) return;
    inputRef.current?.focus();
    inputRef.current?.select();
  }, [failed, attempt]);

  const handleCopy = async () => {
    const ok = await copyToClipboard(value);
    clearTimeout(timer.current);
    setResult(ok ? "copied" : "failed");
    if (ok) timer.current = setTimeout(() => setResult(null), COPIED_MS);
    else setAttempt((n) => n + 1);
  };

  return (
    <Box>
      <Typography
        component="label"
        htmlFor={id}
        variant="s1"
        sx={{ display: "block", mb: 0.5, fontWeight: 500 }}
      >
        {label}
      </Typography>
      <Stack direction="row" spacing={1} alignItems="flex-start">
        <TextField
          id={id}
          value={failed || !masked ? value : masked}
          inputRef={inputRef}
          error={failed}
          hiddenLabel
          multiline
          fullWidth
          size="small"
          inputProps={{
            readOnly: true,
            spellCheck: false,
            "aria-describedby": failed ? `${id}-error` : undefined,
          }}
          sx={{
            // A box that can wrap a long key, as tall as its button on one line.
            "& .MuiInputBase-root": { minHeight: dsSize.control.md },
            "& textarea": {
              fontFamily: "monospace",
              overflowWrap: "anywhere",
            },
          }}
        />
        <Button
          variant="outlined"
          color="inherit"
          onClick={handleCopy}
          aria-label={copied ? `${label} copied` : `Copy ${label}`}
          startIcon={
            <Iconify
              icon={copied ? "solar:check-read-linear" : "solar:copy-linear"}
              width={14}
            />
          }
          sx={{ flexShrink: 0, minWidth: 88 }}
        >
          {copied ? "Copied" : "Copy"}
        </Button>
      </Stack>
      <Box component="span" role="status" sx={visuallyHidden}>
        {copied ? `${label} copied` : ""}
      </Box>
      {failed && (
        <FormHelperText id={`${id}-error`} role="alert" error>
          Couldn&apos;t copy. Press Ctrl+C (Cmd+C on Mac) to copy the selected
          text.
        </FormHelperText>
      )}
    </Box>
  );
}

CopyField.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  masked: PropTypes.string,
};
