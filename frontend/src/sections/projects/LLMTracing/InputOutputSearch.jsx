import { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { IconButton, InputAdornment, TextField } from "@mui/material";
import Iconify from "src/components/iconify";
import { useDebounce } from "src/hooks/use-debounce";
import { getUtf8ByteLength } from "src/api/contracts/filter-contract";
import { INPUT_OUTPUT_SEARCH_MAX_BYTES } from "./inputOutputSearch";

// External filter restoration cancels a pending draft. A successful search
// commit must not remount the input and steal focus while the user is typing.
export default function InputOutputSearch({ value, onChange }) {
  const [draft, setDraft] = useState(value);
  const dirty = useRef(false);
  const settledDraft = useDebounce(draft, 300);
  const tooLong = getUtf8ByteLength(draft) > INPUT_OUTPUT_SEARCH_MAX_BYTES;

  useEffect(() => {
    dirty.current = false;
    setDraft(value);
  }, [value]);

  useEffect(() => {
    if (!dirty.current || tooLong || settledDraft !== draft) return;
    dirty.current = false;
    onChange(draft.trim() ? draft : "");
  }, [draft, settledDraft, tooLong, onChange]);

  return (
    <TextField
      size="small"
      // The icon says Search: the words left fit in the narrowest field.
      placeholder="Input or output"
      inputProps={{ "aria-label": "Search input or output" }}
      value={draft}
      onChange={(event) => {
        dirty.current = true;
        setDraft(event.target.value);
      }}
      error={tooLong}
      helperText={tooLong ? "Use 1,024 UTF-8 bytes or fewer." : undefined}
      // On a phone (below sm) the search grows to fill its toolbar line from
      // 160px, so it can sit beside Trace/Spans; from sm up it is unchanged.
      sx={(theme) => ({
        width: { xs: 240, md: 140, lg: 240 },
        maxWidth: "100%",
        minWidth: 140,
        flexShrink: 1,
        [theme.breakpoints.down("sm")]: {
          width: "auto",
          minWidth: 160,
          flexGrow: 1,
          flexBasis: "160px",
        },
      })}
      InputProps={{
        startAdornment: (
          <InputAdornment position="start">
            <Iconify icon="solar:magnifer-linear" width={14} />
          </InputAdornment>
        ),
        endAdornment: draft ? (
          <InputAdornment position="end">
            <IconButton
              size="small"
              aria-label="Clear input or output search"
              onClick={() => {
                dirty.current = false;
                setDraft("");
                onChange("");
              }}
            >
              <Iconify icon="solar:close-linear" width={13} />
            </IconButton>
          </InputAdornment>
        ) : undefined,
      }}
    />
  );
}

InputOutputSearch.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
};
