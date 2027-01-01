import {
  Alert,
  IconButton,
  Stack,
  Typography,
  useTheme,
  Box,
  Button,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useRef, useState } from "react";
import SvgColor from "../svg-color";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { LoadingButton } from "@mui/lab";
import { useMutation } from "@tanstack/react-query";
import { z } from "zod";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import GeneratePromptForm from "./GeneratePromptForm";
import GeneratedPromptField from "./GeneratedPromptField";
import { ConfirmDialog } from "../custom-dialog";
import { enqueueSnackbar } from "notistack";
import { GENERATE_PROMPT_BUTTONS } from "src/utils/constants";
import { usePromptStreamUrl } from "src/sections/workbench/createPrompt/hooks/usePromptStreamUrl";
import {
  authFailMessage,
  handleAuthFailClose,
  handleDirectPromptTerminal,
  runPromptOverSocket,
} from "src/sections/workbench/createPrompt/common";
import { useBeforeUnload } from "src/hooks/useBeforeUnload";
import { useActiveSocket } from "src/hooks/use-active-socket";
import SideDrawer from "src/components/side-drawer";

const schema = z.object({
  prompt: z.string().min(1, "Prompt is required"),
});

export default function GeneratePromptDrawer({
  open,
  onClose,
  promptFor,
  onApplyPrompt,
  allColumns,
}) {
  const theme = useTheme();
  const [isConfirmDialogOpen, setIsConfirmDialogOpen] = useState(false);
  const promptStreamUrl = usePromptStreamUrl();
  // Identifies the run that owns the drawer. Starting a run, closing the drawer,
  // or unmounting moves it on, so late events from an older run change nothing.
  const activeRunRef = useRef(0);
  // Ends the run under way without a message.
  const cancelRunRef = useRef(null);
  // Registered before useActiveSocket so that on unmount the run ends before its
  // socket closes, and a stream URL that arrives later opens no socket.
  useEffect(() => {
    return () => {
      activeRunRef.current += 1;
      cancelRunRef.current?.();
    };
  }, []);
  const [activeSocketRef, closeActiveSocket] = useActiveSocket();
  const [streamedText, setStreamedText] = useState("");

  const {
    control,
    handleSubmit,
    reset,
    formState: { isValid, isDirty },
    setValue,
  } = useForm({
    resolver: zodResolver(schema),
    defaultValues: {
      prompt: "",
    },
  });
  const [generatedPrompt, setGeneratedPrompt] = useState("");
  const [loadingStage, setLoadingStage] = useState("");
  const [isGeneratingPrompt, setIsGeneratingPrompt] = useState(false);
  // Why the last run gave no prompt. Stays in the drawer until the next run.
  const [errorMessage, setErrorMessage] = useState("");

  const reportFailure = (message) => {
    setErrorMessage(message);
    enqueueSnackbar(message, { variant: "error" });
  };

  const handleButtonClick = (label) => {
    trackEvent(Events.samplePromptSelected);
    setValue("prompt", label, {
      shouldValidate: true,
      shouldDirty: true,
    });
  };

  const { mutate: generatePrompt } = useMutation({
    mutationFn: async ({ prompt, runId = activeRunRef.current }) => {
      const isActiveRun = () => activeRunRef.current === runId;
      let resolvedUrl;
      try {
        resolvedUrl =
          typeof promptStreamUrl === "function"
            ? await promptStreamUrl()
            : promptStreamUrl;
      } catch (err) {
        if (!isActiveRun()) throw err;
        setIsGeneratingPrompt(false);
        setLoadingStage("");
        setGeneratedPrompt("");
        reportFailure("Failed to connect. Please try again.");
        throw err;
      }
      if (!isActiveRun()) throw new Error("Prompt generation cancelled");
      if (typeof resolvedUrl !== "string" || !resolvedUrl.trim()) {
        setIsGeneratingPrompt(false);
        setLoadingStage("");
        setGeneratedPrompt("");
        const err = new Error("Prompt stream WebSocket URL is unavailable");
        reportFailure("Failed to connect. Please try again.");
        throw err;
      }

      return new Promise((resolve, reject) => {
        // We can receive two different "completed" messages:
        // one from llm streaming activity completion and one canonical final completion.
        // settled ensures we resolve/reject only once.
        let settled = false;
        const isSettled = () => settled;
        const markSettled = () => {
          settled = true;
        };
        cancelRunRef.current = () => {
          if (settled) return;
          settled = true;
          reject(new Error("Prompt generation cancelled"));
        };
        const resetGenerationState = () => {
          setStreamedText("");
          setIsGeneratingPrompt(false);
          setLoadingStage("");
          setGeneratedPrompt("");
        };
        const completeGeneration = (message, promptText) => {
          if (settled || !promptText) return;
          settled = true;
          setStreamedText("");
          setIsGeneratingPrompt(false);
          setGeneratedPrompt(promptText);
          resolve(message);
        };

        // @ts-ignore
        const socket = runPromptOverSocket({
          url: resolvedUrl,
          payload: {
            statement: prompt,
            type: "generate_prompt",
          },
          onMessage: (data) => {
            if (!isActiveRun()) return;
            const wsData = data;
            // Surface top-level BE error frames (permission, workspace, etc.)
            // before the type filter so the spinner doesn't hang on 4003/4004.
            const handled = handleDirectPromptTerminal({
              wsData,
              expectedType: "generate_prompt",
              isSettled,
              markSettled,
              cleanup: () => {
                resetGenerationState();
                if (wsData?.status !== "stopped") {
                  setErrorMessage(
                    wsData?.message ||
                      wsData?.error ||
                      "Failed to generate prompt",
                  );
                }
              },
              reject,
              defaultMessage: "Failed to generate prompt",
            });
            if (handled) return;
            if (wsData?.type !== "generate_prompt") return;
            const generatePromptData = wsData;
            const current_activity = generatePromptData?.current_activity;
            if (current_activity) {
              setLoadingStage(current_activity);
            }
            const status = generatePromptData?.status;
            if (
              status === "running" &&
              current_activity === "generate_initial_prompt"
            ) {
              setStreamedText((prev) => prev + generatePromptData?.chunk);
            } else if (status === "completed") {
              // Complete only on canonical final prompt, or final-stage chunk completion
              const rawPromptText =
                generatePromptData?.prompt ||
                (current_activity === "generate_initial_prompt"
                  ? generatePromptData?.chunk
                  : "");
              const promptText =
                typeof rawPromptText === "string" ? rawPromptText.trim() : "";
              const isFinalCompletion =
                generatePromptData?.prompt !== undefined ||
                current_activity === "generate_initial_prompt";
              if (!promptText && isFinalCompletion) {
                if (!settled) {
                  settled = true;
                  resetGenerationState();
                  reportFailure(
                    "No prompt text was generated. Please try again.",
                  );
                  reject(new Error("No prompt text was generated"));
                }
                return;
              }
              completeGeneration(data, promptText);
            }
          },
          onError: (err) => {
            if (settled) return;
            markSettled();
            if (!isActiveRun()) {
              reject(err);
              return;
            }
            resetGenerationState();
            reportFailure(
              typeof err === "string"
                ? err
                : "Failed to connect. Please try again.",
            );
            reject(err);
          },
          onClose: (event) => {
            if (!isActiveRun()) {
              markSettled();
              reject(new Error("Prompt generation cancelled"));
              return;
            }
            const handled = handleAuthFailClose({
              event,
              isSettled,
              markSettled,
              cleanup: () => {
                resetGenerationState();
                setErrorMessage(authFailMessage(event));
              },
              reject,
            });
            if (handled) return;
            if (settled) return;
            settled = true;
            resetGenerationState();
            reportFailure(
              "Connection closed before the prompt was generated. Please try again.",
            );
            reject(
              new Error("WebSocket closed before prompt generation completed"),
            );
          },
        });
        activeSocketRef.current = socket;
      });
    },
    onSuccess: () => {},
    onError: (_error, { runId }) => {
      if (activeRunRef.current === runId) setIsGeneratingPrompt(false);
    },
  });

  const hasGeneratedPrompt = Boolean(generatedPrompt && generatedPrompt.trim());
  const promptGeneratingMode = isGeneratingPrompt || hasGeneratedPrompt;

  const handleGeneratePrompt = (data) => {
    setErrorMessage("");
    setLoadingStage("UNDERSTANDING");
    setIsGeneratingPrompt(true);
    setGeneratedPrompt("");
    setStreamedText("");
    activeRunRef.current += 1;
    generatePrompt({ prompt: data?.prompt, runId: activeRunRef.current });
  };

  const handleClose = (force = false) => {
    const forceOrEvent = typeof force === "boolean" ? force : false;
    if (!forceOrEvent && (isDirty || promptGeneratingMode)) {
      setIsConfirmDialogOpen(true);
    } else {
      activeRunRef.current += 1;
      cancelRunRef.current?.();
      closeActiveSocket();
      reset();
      onClose();
      setGeneratedPrompt("");
      setErrorMessage("");
      setIsConfirmDialogOpen(false);
      setIsGeneratingPrompt(false);
      setLoadingStage("");
    }
  };

  const handleApplyPrompt = () => {
    if (!hasGeneratedPrompt) {
      enqueueSnackbar("No prompt text was generated. Please try again.", {
        variant: "error",
      });
      return;
    }
    onApplyPrompt(promptFor, generatedPrompt);
    handleClose(true);
  };

  // show leave site warning when prompt is being generated
  useBeforeUnload(isGeneratingPrompt || !!generatedPrompt);

  return (
    <>
      <SideDrawer
        size="md"
        open={open}
        onClose={handleClose}
        PaperProps={{
          sx: {
            height: "100vh",
            position: "fixed",
            zIndex: 2,
            overflow: "visible",
          },
        }}
        ModalProps={{
          BackdropProps: {
            style: { backgroundColor: "transparent" },
          },
        }}
      >
        <Box
          sx={{
            padding: theme.spacing(2),
            display: "flex",
            flexDirection: "column",
            rowGap: theme.spacing(2),
            height: "80%",
            flex: 1,
          }}
        >
          <Stack
            direction={"row"}
            gap={theme.spacing(2)}
            alignItems={"flex-start"}
            justifyContent={"space-between"}
          >
            <Stack direction={"column"} gap={0}>
              <Typography
                variant="m3"
                fontWeight={"fontWeightSemiBold"}
                color={"text.primary"}
              >
                {promptGeneratingMode ? "Your prompt" : "Generate a prompt"}
              </Typography>
              <Typography
                variant="s1"
                color="text.primary"
                fontWeight={"fontWeightRegular"}
              >
                {promptGeneratingMode
                  ? `You'll be able to make further changes and improvements later too.`
                  : "You can generate a prompt template by sharing basic details about your task."}
              </Typography>
            </Stack>
            <IconButton
              onClick={handleClose}
              sx={{
                margin: 0,
              }}
            >
              <SvgColor
                sx={{
                  color: "text.primary",
                  height: theme.spacing(3),
                  width: theme.spacing(3),
                }}
                src="/assets/icons/ic_close.svg"
              />
            </IconButton>
          </Stack>
          {errorMessage && !promptGeneratingMode && (
            <Alert severity="error">{errorMessage}</Alert>
          )}
          {promptGeneratingMode ? (
            <GeneratedPromptField
              loadingStage={loadingStage}
              allColumns={allColumns}
              generatedPrompt={generatedPrompt}
              streamedText={streamedText}
            />
          ) : (
            <GeneratePromptForm
              onSubmit={handleSubmit(handleGeneratePrompt)}
              control={control}
            />
          )}
          {!promptGeneratingMode && (
            <Stack
              direction={"row"}
              flexWrap={"wrap"}
              gap={theme.spacing(2, 3)}
            >
              {GENERATE_PROMPT_BUTTONS?.map(({ name, src }, index) => (
                <Button
                  type="button"
                  key={index}
                  sx={{
                    display: "flex",
                    flexDirection: "row",
                    gap: theme.spacing(1),
                    backgroundColor: "background.neutral",
                    border: "1px solid",
                    borderColor: "divider",
                    transition: "border-color 200ms ease-in-out",
                    "&:hover": {
                      borderColor: "divider",
                      backgroundColor: "background.neutral",
                    },
                    "&:focus": {
                      borderColor: "primary.main",
                      outline: "none",
                    },
                    "&:active": {
                      borderColor: "primary.light",
                      backgroundColor: "background.neutral",
                    },
                  }}
                  onClick={(e) => {
                    e.currentTarget.blur();
                    handleButtonClick(name);
                  }}
                >
                  <SvgColor
                    sx={{
                      height: theme.spacing(20 / 8),
                      width: theme.spacing(20 / 8),
                      color: "text.disabled",
                    }}
                    src={src}
                  />
                  <Typography
                    variant="s1"
                    color={"text.primary"}
                    fontWeight={"fontWeightRegular"}
                  >
                    {name}
                  </Typography>
                </Button>
              ))}
            </Stack>
          )}
        </Box>
        <Stack
          direction={"row"}
          sx={{
            gap: theme.spacing(2),
            margin: theme.spacing(2),
            backgroundColor: "background.paper",
          }}
        >
          <Button
            variant="outlined"
            fullWidth
            onClick={handleClose}
            sx={{
              "&:hover": {
                borderColor: "transparent !important",
              },
            }}
          >
            <Typography
              variant="s1"
              color={"text.disabled"}
              fontWeight={"fontWeightMedium"}
            >
              Cancel
            </Typography>
          </Button>
          <LoadingButton
            type="button"
            onClick={
              hasGeneratedPrompt
                ? handleApplyPrompt
                : handleSubmit(handleGeneratePrompt)
            }
            fullWidth
            disabled={isGeneratingPrompt || (!isValid && !hasGeneratedPrompt)}
            loading={isGeneratingPrompt}
            variant="contained"
            color="primary"
            sx={{
              color: "primary.contrastText",
            }}
          >
            <Typography fontWeight={"fontWeightSemiBold"} variant="s1">
              {hasGeneratedPrompt ? "Continue" : "Generate"}
            </Typography>
          </LoadingButton>
        </Stack>
      </SideDrawer>
      <ConfirmDialog
        content="Are you sure you want to close? Your work will be lost"
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={() => handleClose(true)}
          >
            Confirm
          </Button>
        }
        open={isConfirmDialogOpen}
        onClose={() => setIsConfirmDialogOpen(false)}
        title="Confirm Action"
        message="Are you sure you want to close?"
      />
    </>
  );
}

GeneratePromptDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  promptFor: PropTypes.number.isRequired,
  onApplyPrompt: PropTypes.func,
  allColumns: PropTypes.array,
};
