import { Editor } from "@monaco-editor/react";
import {
  Box,
  FormHelperText,
  IconButton,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import _ from "lodash";
import PropTypes from "prop-types";
import React, { useContext, useRef } from "react";
import { Controller } from "react-hook-form";
import Iconify from "../iconify";
import { copyToClipboard } from "src/utils/utils";
import { replayBlockProps } from "src/utils/replay-block";
import { enqueueSnackbar } from "notistack";
import {
  PersonalKeyContext,
  usePersonalKeyText,
} from "../personal-key-snippet-context";

export const FormCodeEditor = ({
  showError = true,
  placeholder = null,
  control,
  fieldName,
  helperText,
  onFocusInput,
  readOnly = false,
  label = "",
  required = false,
  showFormatButton = false,
  theme: customTheme = null,
  ...rest
}) => {
  const muiTheme = useTheme();
  const isDark = muiTheme.palette.mode === "dark";
  const editorTheme = customTheme || (isDark ? "vs-dark" : "vs");
  const editorRef = useRef(null);
  // A read-only snippet next to a personal key control shows the person's key.
  const showsPersonalKey = useContext(PersonalKeyContext) !== null && readOnly;
  const withPersonalKey = usePersonalKeyText();
  const handleCopyClick = (data) => {
    if (data) {
      copyToClipboard(data);
      enqueueSnackbar("Copied to clipboard", {
        variant: "success",
      });
    }
  };

  const handleEditorMount = (editor) => {
    editorRef.current = editor;
    if (readOnly) {
      editor.updateOptions({
        readOnly: true,
        domReadOnly: true,
      });
    }

    // Optional focus listener
    if (typeof onFocusInput === "function") {
      editor.onDidFocusEditorText(() => {
        onFocusInput();
      });
    }
  };

  const handleFormatClick = () => {
    if (editorRef.current) {
      editorRef.current.getAction("editor.action.formatDocument").run();
    }
  };

  return (
    <Controller
      control={control}
      name={fieldName}
      render={({ field: { ref, ...restField }, formState: { errors } }) => {
        const errorMessage = _.get(errors, `${fieldName}.message`);
        const isError = !!errorMessage;
        // The key is only shown, never saved in the form. Monaco reports a new
        // value of a read-only editor to onChange, so it gets none.
        const shownField = showsPersonalKey
          ? {
              ...restField,
              value: withPersonalKey(restField.value),
              onChange: undefined,
            }
          : restField;

        return (
          <Box
            sx={{
              position: "relative",
              display: "flex",
              flexDirection: "column",
              gap: 1,
              ...rest?.sx,
            }}
          >
            <Typography
              typography={"s2"}
              fontWeight={"fontWeightSemiBold"}
              display={"flex"}
              flexDirection={"row"}
              color={"text.secondary"}
            >
              {label}
              {required && (
                <Typography
                  position={"relative"}
                  top={-4}
                  color={"status.danger.fg"}
                >{`*`}</Typography>
              )}
            </Typography>
            <Box {...(showsPersonalKey ? replayBlockProps() : {})}>
              {showFormatButton && (
                <Tooltip
                  sx={{ position: "absolute", top: 8, zIndex: 1, right: 40 }}
                  title="Format"
                  arrow
                >
                  <IconButton onClick={handleFormatClick}>
                    <Iconify
                      icon="solar:notes-linear"
                      sx={{ color: "text.disabled" }}
                    />
                  </IconButton>
                </Tooltip>
              )}
              <Tooltip
                sx={{ position: "absolute", top: 0, zIndex: 1, right: 4 }}
                title="Copy"
                arrow
              >
                <IconButton onClick={() => handleCopyClick(shownField.value)}>
                  {rest?.copyIcon ? (
                    rest?.copyIcon
                  ) : (
                    <Iconify
                      icon="solar:copy-linear"
                      sx={{ color: "text.disabled" }}
                    />
                  )}
                </IconButton>
              </Tooltip>
              {restField.value === "" && placeholder && (
                <Typography
                  sx={{
                    position: "absolute",
                    top: 9,
                    left: 11,
                    color: "text.disabled",
                    fontStyle: "italic",
                    pointerEvents: "none",
                    zIndex: 1,
                    fontSize: 11,
                  }}
                >
                  {placeholder}
                </Typography>
              )}

              <Editor
                {...shownField}
                {...rest}
                theme={editorTheme}
                onMount={handleEditorMount}
              />
            </Box>
            {((isError && showError) || helperText) && (
              <FormHelperText
                sx={{ marginTop: 0, marginLeft: 0 }}
                error={isError}
              >
                {errorMessage || helperText}
              </FormHelperText>
            )}
          </Box>
        );
      }}
    />
  );
};

FormCodeEditor.propTypes = {
  control: PropTypes.any,
  fieldName: PropTypes.string,
  helperText: PropTypes.string,
  readOnly: PropTypes.bool,
  onFocusInput: PropTypes.func,
  showError: PropTypes.bool,
  required: PropTypes.bool,
  label: PropTypes.string,
  showFormatButton: PropTypes.bool,
  placeholder: PropTypes.any,
  theme: PropTypes.string,
};
