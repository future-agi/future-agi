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
      // 160px, so it can sit beside Trace/Spans; from sm up it takes the room
      // there is, from 120px (where the toolbar still fits beside the tabs)
      // to 240px.
      sx={(theme) => ({
        width: 120,
        minWidth: 120,
        maxWidth: 240,
        flex: "1000 1 120px",
        // As high as the buttons beside it, the icon close to its words.
        [theme.breakpoints.up("sm")]: {
          "&& .MuiInputBase-root": {
            height: 26,
            minHeight: 26,
            pl: 1,
            pr: 0.5,
            fontSize: 11,
          },
          "& .MuiInputBase-input": { py: 0, pl: 0, pr: 0.5 },
          "& .MuiInputAdornment-positionStart": { mr: 0.5 },
        },
        [theme.breakpoints.down("sm")]: {
          width: "auto",
          minWidth: 160,
          maxWidth: "100%",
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
