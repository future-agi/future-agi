import { InputAdornment, TextField } from "@mui/material";
import PropTypes from "prop-types";
import React, { forwardRef, useCallback, useRef } from "react";
import Iconify from "../iconify";
import { useCombinedRefs } from "src/hooks/use-combined-refs";
import ProviderLogo from "src/components/provider-logo";

const SearchField = forwardRef(
  (
    {
      id,
      label,
      searchedValue,
      setSearchedValue,
      getValue,
      onChange,
      isFocus,
      setIsFocus,
      setOpenDropdown,
      openDropdown,
      sx = {},
      modelRef,
      showIcon,
      logoUrl,
      provider,
      multiple,
      onClick,
      // Used by the dropdown menu, not the TextField input.
      // eslint-disable-next-line no-unused-vars
      hideCreateLabel: _hideCreateLabel,
      // Filter ``shrink`` out of ``rest`` — see rhf-text-field.jsx note.
      // eslint-disable-next-line no-unused-vars
      shrink: _shrink,
      ...rest
    },
    ref,
  ) => {
    const blurTimeoutRef = useRef(null);
    const combinedRef = useCombinedRefs(modelRef, ref);

    const handleOnFocus = useCallback(() => {
      if (blurTimeoutRef.current) {
        clearTimeout(blurTimeoutRef.current);
        blurTimeoutRef.current = null;
      }
      setIsFocus(true);
      rest?.onFocus?.();
    }, [rest, setIsFocus]);

    const handleOnBlur = useCallback(() => {
      blurTimeoutRef.current = setTimeout(() => {
        if (!multiple) {
          setIsFocus(false);
          rest?.onBlur?.();
        }
        blurTimeoutRef.current = null;
      }, 300);
    }, [multiple, rest, setIsFocus]);

    const handleOnClear = useCallback(
      (e) => {
        e.stopPropagation();
        if (blurTimeoutRef.current) {
          clearTimeout(blurTimeoutRef.current);
          blurTimeoutRef.current = null;
        }
        setSearchedValue("");
        setIsFocus(true);
        ref?.current?.focus();
      },
      [ref, setIsFocus, setSearchedValue],
    );

    const handleOnChange = useCallback(
      (e) => {
        setSearchedValue(e.target.value);
      },
      [setSearchedValue],
    );

    const handleDropdownIconClick = useCallback(
      (e) => {
        e.stopPropagation();
        if (rest?.disabled) return;
        if (isFocus) {
          handleOnBlur();
        } else {
          handleOnFocus();
          ref?.current?.focus();
        }
      },
      [rest?.disabled, isFocus, handleOnBlur, handleOnFocus, ref],
    );

    return (
      <TextField
        {...rest}
        focused={isFocus}
        autoComplete="off"
        inputRef={combinedRef}
        type="text"
        label={label}
        onClick={() => {
          setOpenDropdown(true);
          onClick?.();
        }}
        onChange={handleOnChange}
        onFocus={handleOnFocus}
        onBlur={handleOnBlur}
        value={isFocus ? searchedValue : getValue}
        aria-describedby={id}
        placeholder="Select Option"
        sx={{
          input: { color: "text.secondary" },
          textarea: { color: "text.secondary" },
          "& .MuiOutlinedInput-root": {
            "& fieldset": {
              borderColor: "divider",
              borderBottomLeftRadius: "4px",
              borderBottomRightRadius: "4px",
            },
            "&:hover fieldset": {
              borderColor: "divider",
            },
            "&.Mui-focused fieldset": {
              borderColor: "divider",
              borderBottomLeftRadius: 0,
              borderBottomRightRadius: 0,
            },
          },
          "& .MuiInputBase-input::placeholder": {
            color: "text.disabled",
            opacity: 0.7,
          },
          "& .MuiOutlinedInput-root:hover .MuiOutlinedInput-notchedOutline": {
            borderColor: rest?.error ? "status.danger.border" : "divider",
          },
          "& .MuiOutlinedInput-root.Mui-focused .MuiOutlinedInput-notchedOutline":
            {
              borderColor: rest?.error ? "status.danger.border" : "divider",
            },
          ...sx,
        }}
        InputLabelProps={{
          ...rest.InputLabelProps,
          shrink: true,
          sx: {
            color: "text.primary",
          },
        }}
        InputProps={{
          ...rest.InputProps,
          startAdornment:
            showIcon && (logoUrl || provider || getValue) && !isFocus ? (
              <InputAdornment position="start">
                <ProviderLogo provider={provider} model={getValue} size={18} />
              </InputAdornment>
            ) : undefined,
          endAdornment: (
            <InputAdornment position="end">
              {isFocus && searchedValue ? (
                <Iconify
                  icon="solar:close-linear"
                  width={16}
                  sx={{ cursor: "pointer", color: "text.primary" }}
                  onClick={handleOnClear}
                />
              ) : !isFocus && getValue && !rest.disabled ? (
                <Iconify
                  icon="solar:close-linear"
                  width={16}
                  sx={{ cursor: "pointer", color: "text.primary" }}
                  onClick={(e) => onChange(e, true)}
                />
              ) : (
                <Iconify
                  icon="solar:alt-arrow-down-linear"
                  width={16}
                  sx={{
                    cursor: rest?.disabled ? "not-allowed" : "pointer",
                    color: "text.primary",
                    transform: openDropdown ? "rotate(180deg)" : "none",
                    transition: "transform 0.2s",
                  }}
                  onClick={handleDropdownIconClick}
                />
              )}
            </InputAdornment>
          ),
        }}
      />
    );
  },
);

export default SearchField;

SearchField.displayName = "SearchField";

SearchField.propTypes = {
  id: PropTypes.string,
  label: PropTypes.string,
  searchedValue: PropTypes.string,
  setSearchedValue: PropTypes.func,
  getValue: PropTypes.string,
  onChange: PropTypes.func,
  isFocus: PropTypes.bool,
  setIsFocus: PropTypes.func,
  sx: PropTypes.object,
  setOpenDropdown: PropTypes.func,
  modelRef: PropTypes.oneOfType([PropTypes.object, PropTypes.func]),
  showIcon: PropTypes.bool,
  logoUrl: PropTypes.string,
  provider: PropTypes.oneOfType([PropTypes.string, PropTypes.array]),
  multiple: PropTypes.bool,
  openDropdown: PropTypes.bool,
  onClick: PropTypes.func,
  hideCreateLabel: PropTypes.bool,
  shrink: PropTypes.bool,
};
