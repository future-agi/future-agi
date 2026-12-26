import { useCallback, useEffect, useRef, useState } from "react";
import type { ChangeEvent, KeyboardEvent } from "react";
import { IconButton, InputAdornment, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import FormSearchField from "./FormSearchField";
import { useDebouncedFunction } from "src/hooks/use-debounced-function";

const SEARCH_DEBOUNCE_MS = 300;
const SEARCH_KEY = "search";
const ONE_SEARCH = () => SEARCH_KEY;

interface DebouncedSearchFieldProps {
  // Names the box, and is its placeholder unless one is given.
  label: string;
  onSearch: (text: string) => void;
  initialText?: string;
  // The search the screen shows now, exactly as onSearch got it. Give it when
  // the screen can change the search itself ("Clear filters"): the box follows
  // it, and leaving the box searches at once, so whatever is clicked next acts
  // on the text as typed.
  value?: string;
  placeholder?: string;
  maxLength?: number;
  // The magnifier's look, where a screen draws it differently.
  iconProps?: { width?: number; sx?: object };
  // Shows a × with this name while there is text.
  clearLabel?: string;
  // Enter searches at once; with nothing left to search it calls this instead.
  onEnter?: (event: KeyboardEvent) => void;
  fullWidth?: boolean;
  sx?: object;
}

// Holds the text being typed, so only the settled search renders the screen.
export default function DebouncedSearchField({
  label,
  onSearch,
  initialText = "",
  value,
  placeholder = label,
  maxLength,
  iconProps,
  clearLabel,
  onEnter,
  fullWidth,
  sx,
}: DebouncedSearchFieldProps) {
  // Typed but not searched yet; null once it has been.
  const [draft, setDraft] = useState<string | null>(null);
  const [searched, setSearched] = useState(initialText);
  const text = draft ?? value ?? searched;
  const input = useRef<HTMLInputElement>(null);

  // The screen can render again before a search settles; the newest onSearch
  // is the one that knows its other filters.
  const latest = useRef(onSearch);
  useEffect(() => {
    latest.current = onSearch;
  }, [onSearch]);
  const reported = useRef<string | null>(null);
  const search = useCallback((next: string) => {
    reported.current = next;
    setDraft(null);
    setSearched(next);
    latest.current(next);
  }, []);
  const report = useDebouncedFunction(search, SEARCH_DEBOUNCE_MS, ONE_SEARCH);
  const { cancel } = report;

  // The screen changed the search itself, so what was being typed goes: its
  // search would undo the change. Our own search coming back is no change.
  const shown = useRef(value);
  useEffect(() => {
    if (value === shown.current) return;
    shown.current = value;
    const isOurs = value === reported.current;
    reported.current = null;
    if (isOurs) return;
    cancel(SEARCH_KEY);
    setDraft(null);
  }, [value, cancel]);

  const type = (next: string) => {
    setDraft(next);
    report(next);
  };
  const commit = () => {
    if (draft !== null) report.flush(SEARCH_KEY);
  };

  return (
    <FormSearchField
      placeholder={placeholder}
      searchQuery={text}
      onChange={(event: ChangeEvent<HTMLInputElement>) =>
        type(event.target.value)
      }
      onKeyDown={(event: KeyboardEvent) => {
        if (event.key !== "Enter") return;
        if (draft !== null) {
          event.preventDefault();
          commit();
        } else if (onEnter) {
          event.preventDefault();
          onEnter(event);
        }
      }}
      onBlur={value === undefined ? undefined : commit}
      inputRef={input}
      inputProps={{ "aria-label": label, maxLength }}
      iconProps={iconProps}
      InputProps={
        clearLabel && text
          ? {
              endAdornment: (
                <InputAdornment position="end">
                  <Tooltip arrow title={clearLabel}>
                    <IconButton
                      size="small"
                      edge="end"
                      aria-label={clearLabel}
                      onClick={() => {
                        type("");
                        report.flush(SEARCH_KEY);
                        input.current?.focus();
                      }}
                    >
                      <Iconify icon="solar:close-circle-linear" width={15} />
                    </IconButton>
                  </Tooltip>
                </InputAdornment>
              ),
            }
          : undefined
      }
      fullWidth={fullWidth}
      sx={sx}
    />
  );
}
