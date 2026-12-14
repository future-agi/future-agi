import React, { useState, useId } from "react";
import PropTypes from "prop-types";
import { Box, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import { TAG_COLORS, hashColor } from "./tagUtils";

const MAX_SUGGESTIONS = 8;

/**
 * TagInput — input field for creating a new tag with color selection.
 *
 * Props:
 *   onAdd          — called with { name, color } when user presses Enter or
 *                    picks a suggestion
 *   onCancel       — called when user presses Escape or input blurs empty
 *   existingNames  — array of names to prevent duplicates
 *   suggestions    — existing tags ({ name, color } or names) offered while
 *                    typing; omit for a plain input
 *   onQueryChange  — called with the trimmed text whenever it changes
 *   disabled       — disables input
 *   placeholder    — placeholder text
 *   autoFocus      — auto-focus on mount
 *   compact        — smaller variant for inline use
 */
const TagInput = ({
  onAdd,
  onCancel,
  existingNames = [],
  suggestions,
  onQueryChange,
  disabled = false,
  placeholder = "Add tag...",
  autoFocus = true,
  compact = false,
}) => {
  const [value, setValue] = useState("");
  const [selectedColor, setSelectedColor] = useState(null);
  // The suggestion highlighted with the arrow keys, kept by name so a list
  // that refreshes while typing never moves the highlight to another tag.
  const [activeName, setActiveName] = useState(null);
  const [focused, setFocused] = useState(Boolean(autoFocus));
  const [dismissed, setDismissed] = useState(false);
  const listId = useId();

  const query = value.trim();

  // Suggestions containing the typed text (any case), leaving out tags the
  // item already has.
  const matches = [];
  if (suggestions && query && !disabled) {
    const needle = query.toLowerCase();
    const seen = new Set(existingNames);
    for (const suggestion of suggestions) {
      const name =
        typeof suggestion === "string" ? suggestion : suggestion?.name;
      if (!name || seen.has(name) || !name.toLowerCase().includes(needle)) {
        continue;
      }
      seen.add(name);
      matches.push({ name, color: suggestion?.color || hashColor(name) });
      if (matches.length === MAX_SUGGESTIONS) break;
    }
  }
  const activeIndex = matches.findIndex((m) => m.name === activeName);
  const listOpen = focused && !dismissed && matches.length > 0;

  const previewColor =
    selectedColor || (query ? hashColor(query) : TAG_COLORS[0]);

  const clear = () => {
    setValue("");
    setSelectedColor(null);
    setActiveName(null);
    setDismissed(false);
    onQueryChange?.("");
  };

  const addTag = (name, color) => {
    if (!name) return;
    if (!existingNames.includes(name)) onAdd({ name, color });
    clear();
  };

  const handleSubmit = () => addTag(query, selectedColor || hashColor(query));

  // A picked suggestion is added exactly as if its name had been typed.
  const handleSelect = (tag) => addTag(tag.name, selectedColor || tag.color);

  const handleChange = (e) => {
    setValue(e.target.value);
    setActiveName(null);
    setFocused(true);
    setDismissed(false);
    onQueryChange?.(e.target.value.trim());
  };

  const handleKeyDown = (e) => {
    if ((e.key === "ArrowDown" || e.key === "ArrowUp") && listOpen) {
      e.preventDefault();
      const last = matches.length - 1;
      let next;
      if (e.key === "ArrowDown") {
        next = activeIndex >= last ? 0 : activeIndex + 1;
      } else {
        next = activeIndex <= 0 ? last : activeIndex - 1;
      }
      setActiveName(matches[next].name);
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault();
      if (activeIndex >= 0) handleSelect(matches[activeIndex]);
      else handleSubmit();
    }
    if (e.key === "Escape") {
      if (listOpen) {
        e.preventDefault();
        e.stopPropagation();
        setDismissed(true);
        setActiveName(null);
        return;
      }
      onCancel?.();
    }
  };

  const handleCycleColor = () => {
    const current =
      selectedColor || (value.trim() ? hashColor(value.trim()) : TAG_COLORS[0]);
    const idx = TAG_COLORS.indexOf(current);
    setSelectedColor(TAG_COLORS[(idx + 1) % TAG_COLORS.length]);
  };

  const fontSize = compact ? 11 : 12;
  const dotSize = compact ? 10 : 12;
  const paletteSize = compact ? 12 : 14;

  const comboboxProps = suggestions
    ? {
        role: "combobox",
        "aria-autocomplete": "list",
        "aria-expanded": listOpen,
        "aria-controls": listOpen ? listId : undefined,
        "aria-activedescendant":
          activeIndex >= 0 ? `${listId}-${activeIndex}` : undefined,
      }
    : {};

  return (
    <Stack gap={0.5}>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          border: "1px solid",
          borderColor: value.trim() ? previewColor : "divider",
          borderRadius: "4px",
          px: compact ? 0.5 : 1,
          py: compact ? 0.25 : 0.5,
          transition: "border-color 150ms",
        }}
      >
        {/* Color dot — click to cycle */}
        <Box
          onClick={handleCycleColor}
          sx={{
            width: dotSize,
            height: dotSize,
            borderRadius: "50%",
            bgcolor: previewColor,
            cursor: "pointer",
            flexShrink: 0,
            transition: "background-color 150ms",
          }}
        />
        <Box
          component="input"
          autoFocus={autoFocus}
          placeholder={placeholder}
          value={value}
          onChange={handleChange}
          onKeyDown={handleKeyDown}
          onFocus={() => {
            setFocused(true);
            setDismissed(false);
          }}
          onBlur={() => {
            setFocused(false);
            setActiveName(null);
            if (!value.trim()) onCancel?.();
          }}
          disabled={disabled}
          {...comboboxProps}
          sx={{
            border: "none",
            outline: "none",
            flex: 1,
            fontSize,
            color: "text.primary",
            bgcolor: "transparent",
            minWidth: compact ? 60 : 80,
            "&::placeholder": { color: "text.disabled" },
          }}
        />
        {value.trim() && (
          <Box
            onMouseDown={(e) => e.preventDefault()}
            onClick={handleSubmit}
            sx={{
              cursor: "pointer",
              display: "flex",
              alignItems: "center",
              color: previewColor,
              "&:hover": { opacity: 0.7 },
            }}
          >
            <Iconify
              icon="solar:arrow-left-down-linear"
              width={compact ? 12 : 14}
            />
          </Box>
        )}
      </Box>

      {/* Existing tags matching the typed text */}
      {listOpen && (
        <Box
          id={listId}
          role="listbox"
          aria-label="Existing tags"
          onMouseDown={(e) => e.preventDefault()} // keep focus in the input
          sx={{
            maxHeight: 160,
            overflowY: "auto",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            py: 0.25,
          }}
        >
          {matches.map((tag, idx) => (
            <Box
              key={tag.name}
              id={`${listId}-${idx}`}
              role="option"
              aria-selected={idx === activeIndex}
              onClick={() => handleSelect(tag)}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.75,
                px: 1,
                py: 0.5,
                cursor: "pointer",
                fontSize,
                color: "text.primary",
                bgcolor: idx === activeIndex ? "action.hover" : "transparent",
                "&:hover": { bgcolor: "action.hover" },
              }}
            >
              <Box
                sx={{
                  width: dotSize,
                  height: dotSize,
                  borderRadius: "50%",
                  bgcolor: tag.color,
                  flexShrink: 0,
                }}
              />
              <Box
                component="span"
                sx={{
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {tag.name}
              </Box>
            </Box>
          ))}
        </Box>
      )}

      {/* Color palette — shown when user is typing */}
      {value.trim() && (
        <Stack direction="row" gap="3px" sx={{ pl: 0.25 }}>
          {TAG_COLORS.map((c) => (
            <Box
              key={c}
              onMouseDown={(e) => e.preventDefault()} // prevent blur
              onClick={() => setSelectedColor(c)}
              sx={{
                width: paletteSize,
                height: paletteSize,
                borderRadius: "50%",
                bgcolor: c,
                cursor: "pointer",
                border: "2px solid",
                borderColor:
                  c === previewColor ? "text.primary" : "transparent",
                transition: "border-color 120ms",
              }}
            />
          ))}
        </Stack>
      )}
    </Stack>
  );
};

TagInput.propTypes = {
  onAdd: PropTypes.func.isRequired,
  onCancel: PropTypes.func,
  existingNames: PropTypes.arrayOf(PropTypes.string),
  suggestions: PropTypes.arrayOf(
    PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.shape({
        name: PropTypes.string.isRequired,
        color: PropTypes.string,
      }),
    ]),
  ),
  onQueryChange: PropTypes.func,
  disabled: PropTypes.bool,
  placeholder: PropTypes.string,
  autoFocus: PropTypes.bool,
  compact: PropTypes.bool,
};

export default React.memo(TagInput);
