import React, { useMemo, useState } from "react";
import {
  Box,
  IconButton,
  InputAdornment,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { FormCodeEditor } from "../form-code-editor";
import { ShowComponent } from "../show";
import { editorOptions } from "./KeysHelper";
import PropTypes from "prop-types";
import FormTextFieldV2 from "../FormTextField/FormTextFieldV2";
import { replayBlockProps } from "src/utils/replay-block";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import "react-json-view-lite/dist/index.css";
import "./ApiKeyForm.css";

const APIKeyForm = ({
  control,
  onFocusInput = () => {},
  onKeyDown = () => {},
  fieldName = "key",
  isJsonKey = false,
  showJsonField = true,
  label = "API Key",
  placeholder = "",
  onChange = () => {},
  required = false,
  size = "small",
  fullWidth = true,
  disabled = false,
  InputProps: propInputProps,
  ...restProps
}) => {
  const theme = useTheme();
  const [showKey, setShowKey] = useState(false);

  const formWrapperStyles = useMemo(
    () => ({
      width: "100%",
      display: "flex",
      flexDirection: "column",
      gap: theme.spacing(2),
    }),
    [theme],
  );

  return (
    <Box {...replayBlockProps(AUTH_REPLAY_MASK_CLASS)}>
      <Box sx={formWrapperStyles}>
        <ShowComponent condition={showJsonField && !isJsonKey}>
          <FormTextFieldV2
            control={control}
            fieldName={fieldName}
            fieldType={showKey ? "text" : "password"}
            label={label}
            placeholder={placeholder}
            onChange={onChange}
            onFocus={onFocusInput}
            onKeyDown={onKeyDown}
            required={required}
            size={size}
            fullWidth={fullWidth}
            helperText=""
            defaultValue=""
            onBlur={() => {}}
            disabled={disabled}
            InputProps={{
              ...(propInputProps || {}),
              endAdornment: (
                <InputAdornment position="end">
                  <IconButton
                    size="small"
                    edge="end"
                    aria-label={showKey ? "Hide API key" : "Show API key"}
                    onClick={() => setShowKey((prev) => !prev)}
                    disabled={disabled}
                  >
                    <Iconify
                      icon={
                        showKey
                          ? "solar:eye-closed-linear"
                          : "solar:eye-linear"
                      }
                      width={18}
                    />
                  </IconButton>
                </InputAdornment>
              ),
            }}
            {...restProps}
          />
        </ShowComponent>

        <ShowComponent condition={showJsonField && isJsonKey}>
          <>
            {placeholder && (
              <Typography
                variant="s1"
                fontWeight="fontWeightRegular"
                color="text.primary"
              >
                {placeholder}
              </Typography>
            )}
            <FormCodeEditor
              editorOptions={editorOptions}
              height="250px"
              defaultLanguage="json"
              options={{
                lineNumbers: "off",
                lineDecorationsWidth: 0,
                lineNumbersMinChars: 2,
                glyphMargin: false,
              }}
              theme={
                theme.palette.mode === "dark" ? "vs-dark" : "xcode-default"
              }
              language="json"
              control={control}
              fieldName={fieldName}
              className="json-editor"
              helperText=""
              showError={true}
              onFocusInput={onFocusInput}
              sx={{ width: "100%" }}
            />
          </>
        </ShowComponent>
      </Box>
    </Box>
  );
};

APIKeyForm.propTypes = {
  control: PropTypes.object,
  onFocusInput: PropTypes.func,
  onKeyDown: PropTypes.func,
  fieldName: PropTypes.string,
  isJsonKey: PropTypes.bool,
  showJsonField: PropTypes.bool,
  label: PropTypes.string,
  onChange: PropTypes.func,
  placeholder: PropTypes.string,
  required: PropTypes.bool,
  size: PropTypes.string,
  fullWidth: PropTypes.bool,
  sx: PropTypes.object,
  disabled: PropTypes.bool,
  InputProps: PropTypes.object,
};

export default APIKeyForm;
