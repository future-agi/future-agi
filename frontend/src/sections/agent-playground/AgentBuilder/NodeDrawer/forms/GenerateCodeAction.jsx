// "Generate with AI" for the code node: a sparkle button in the editor's corner
// opens an "Ask for changes" box above it; the generated code goes into the
// editor, where Retry asks again and Dismiss restores the code from before.
// Nothing is saved; the user reviews the code, then saves.
import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  CircularProgress,
  IconButton,
  InputBase,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import VoiceInput from "src/sections/simulate/environments/buildEnvironment/console/VoiceInput";
import { useGenerateNodeCode } from "src/api/agent-playground/nodes";
import { buildCodeRequest, generateCodeErrorText } from "./generateCode";

const AI_ICON = "/assets/icons/navbar/ic_falcon_ai.svg";

export default function GenerateCodeAction({
  children,
  getCode,
  onChange,
  language,
  inputNames,
  disabled,
}) {
  const [open, setOpen] = useState(false);
  const [description, setDescription] = useState("");
  // The code from before the first generation, and the last request sent.
  const [original, setOriginal] = useState(null);
  const lastAsk = useRef(null);
  // The drawer reuses one form for every node: a result that arrives after
  // this editor went away (another node opened) must not land in it.
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const { mutateAsync, isPending } = useGenerateNodeCode();

  const ask = async (text, code) => {
    const body = buildCodeRequest({
      description: text,
      language,
      inputs: inputNames,
      code,
    });
    try {
      const generated = await mutateAsync(body);
      if (!mounted.current) return;
      if (typeof generated !== "string" || !generated) throw new Error("empty");
      if (original === null) setOriginal(code ?? "");
      lastAsk.current = { text, code };
      onChange(generated);
      setDescription("");
    } catch (error) {
      if (!mounted.current) return;
      enqueueSnackbar(generateCodeErrorText(error), { variant: "error" });
    }
  };

  const send = () => {
    if (description.trim() && !isPending) ask(description, getCode());
  };
  const retry = () => {
    if (lastAsk.current) ask(lastAsk.current.text, lastAsk.current.code);
  };
  const reset = () => {
    setOpen(false);
    setOriginal(null);
    setDescription("");
    lastAsk.current = null;
  };
  const dismiss = () => {
    if (original !== null) onChange(original);
    reset();
  };

  const hasResult = original !== null;

  return (
    <Stack spacing={1}>
      {open && !disabled && (
        <Stack
          spacing={1}
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            p: 1.5,
            bgcolor: "background.paper",
          }}
          data-testid="code-generate-panel"
        >
          <Stack direction="row" spacing={1} alignItems="flex-start">
            <InputBase
              autoFocus
              fullWidth
              multiline
              minRows={2}
              maxRows={6}
              placeholder="Ask for changes"
              inputProps={{ "aria-label": "Ask for changes" }}
              value={description}
              disabled={isPending}
              onChange={(e) => setDescription(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  send();
                }
                if (e.key === "Escape") (hasResult ? dismiss : reset)();
              }}
              sx={{ typography: "s1", flex: 1 }}
            />
            {hasResult ? (
              <>
                <Button
                  size="small"
                  variant="outlined"
                  color="primary"
                  startIcon={<Iconify icon="solar:restart-linear" width={16} />}
                  disabled={isPending}
                  onClick={retry}
                >
                  Retry
                </Button>
                <Button
                  size="small"
                  variant="outlined"
                  color="error"
                  startIcon={
                    <Iconify icon="solar:close-circle-linear" width={16} />
                  }
                  disabled={isPending}
                  onClick={dismiss}
                >
                  Dismiss
                </Button>
              </>
            ) : (
              <IconButton size="small" aria-label="Close" onClick={reset}>
                <Iconify icon="solar:close-linear" width={16} />
              </IconButton>
            )}
          </Stack>
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            justifyContent="flex-end"
          >
            <VoiceInput onTranscript={setDescription} disabled={isPending} />
            <IconButton
              size="small"
              aria-label="Send"
              disabled={isPending || !description.trim()}
              onClick={send}
              sx={{
                bgcolor: "primary.main",
                color: "primary.contrastText",
                "&:hover": { bgcolor: "primary.dark" },
              }}
            >
              <Iconify icon="solar:arrow-up-linear" width={16} />
            </IconButton>
          </Stack>
        </Stack>
      )}
      <Box sx={{ position: "relative" }}>
        {children}
        {isPending && (
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            justifyContent="center"
            role="status"
            sx={{
              position: "absolute",
              inset: 0,
              bgcolor: "background.paper",
              opacity: 0.9,
              zIndex: 2,
            }}
          >
            <CircularProgress size={14} />
            <Typography typography="s1" color="text.secondary">
              Generating...
            </Typography>
          </Stack>
        )}
        {!open && !disabled && (
          <Tooltip title="Generate code with AI" arrow placement="left">
            <IconButton
              size="small"
              aria-label="Generate with AI"
              onClick={() => setOpen(true)}
              sx={{
                position: "absolute",
                bottom: 12,
                right: 12,
                zIndex: 1,
                bgcolor: "status.discovery.bg",
                "&:hover": { bgcolor: "status.discovery.bg" },
              }}
            >
              <SvgColor
                src={AI_ICON}
                sx={{ width: 18, height: 18, color: "primary.main" }}
              />
            </IconButton>
          </Tooltip>
        )}
      </Box>
    </Stack>
  );
}

GenerateCodeAction.propTypes = {
  children: PropTypes.node,
  getCode: PropTypes.func.isRequired,
  onChange: PropTypes.func.isRequired,
  language: PropTypes.string.isRequired,
  inputNames: PropTypes.arrayOf(PropTypes.string),
  disabled: PropTypes.bool,
};
