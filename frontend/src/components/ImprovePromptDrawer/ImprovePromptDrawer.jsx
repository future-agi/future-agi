import { Box, Button, Collapse } from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { useMutation } from "@tanstack/react-query";
import ImprovePromptFormLeft from "./ImprovePromptFormLeft";
import ImprovedPrompt from "./ImprovedPrompt";
import { ConfirmDialog } from "../custom-dialog";
import { enqueueSnackbar } from "notistack";
import { extractTextFromPrompt } from "./common";
import logger from "src/utils/logger";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useParams } from "react-router";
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

export const IMPROVE_PROMPT_TIMEOUT_MS = 120_000;

const schema = z.object({
  prompt: z.string().min(1, "Prompt is required"),
});
export default function ImprovePromptDrawer({
  open,
  onClose,
  variables,
  existingPrompt,
  onApplyPrompt,
  promptFor,
  askForPrompt = false,
}) {
  const { id } = useParams();
  const extractedPromptText = extractTextFromPrompt(existingPrompt);
  // The server refuses to improve an empty prompt. With askForPrompt, a
  // message without text gets a field for the prompt to improve; its text is
  // kept until the window closes, so a failed run can be tried again.
  const [typedPrompt, setTypedPrompt] = useState("");
  const asksForPrompt = askForPrompt && !extractedPromptText.trim();
  const [showImrpovedPrompt, setShowImrpovedPrompt] = useState(false);
  const [openConfirmDialog, setOpenConfirmDialog] = useState(false);
  const [currentPrompt, setCurrentPrompt] = useState(0);
  const [streamedText, setStreamedText] = useState("");
  const [loadingStage, setLoadingStage] = useState("");
  const [isImprovingPrompt, setIsImprovingPrompt] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");
  const [followUpPrompts, setFollowUpPrompts] = useState([]);
  const followUpMessagesContainerRef = useRef(null);
  const [promptHistory, setPromptHistory] = useState([]);
  const scrollTimeoutRef = useRef(null);
  const generationTimeoutRef = useRef(null);

  const clearGenerationTimeout = () => {
    if (generationTimeoutRef.current) {
      clearTimeout(generationTimeoutRef.current);
      generationTimeoutRef.current = null;
    }
  };
  const improvedPromptCloseClicked = useRef(false);
  const cancelRunRef = useRef(null);
  // The request under way, until it gives a result or the drawer closes.
  const pendingRequestRef = useRef(null);
  // The instruction a failed run put back into the field.
  const restoredInstructionRef = useRef(null);
  // Register cancel cleanup BEFORE useActiveSocket so on unmount the active
  // run settles quietly before useActiveSocket closes the underlying socket.
  useEffect(() => {
    return () => {
      cancelRunRef.current?.();
      cancelRunRef.current = null;
    };
  }, []);
  const [activeSocketRef, closeActiveSocket] = useActiveSocket();
  const promptStreamUrl = usePromptStreamUrl();

  const {
    control,
    handleSubmit,
    reset,
    getValues,
    setValue,
    formState: { isValid },
  } = useForm({
    resolver: zodResolver(schema),
    defaultValues: {
      prompt: "",
    },
  });

  const { mutate: improvePrompt } = useMutation({
    mutationFn: async (data) => {
      let resolvedUrl;
      try {
        resolvedUrl =
          typeof promptStreamUrl === "function"
            ? await promptStreamUrl()
            : promptStreamUrl;
      } catch (err) {
        setIsImprovingPrompt(false);
        setLoadingStage("");
        setErrorMessage("Failed to connect. Please try again.");
        enqueueSnackbar("Failed to connect. Please try again.", {
          variant: "error",
        });
        throw err;
      }
      if (typeof resolvedUrl !== "string" || !resolvedUrl.trim()) {
        setIsImprovingPrompt(false);
        setLoadingStage("");
        setErrorMessage("Failed to connect. Please try again.");
        const err = new Error("Prompt stream WebSocket URL is unavailable");
        enqueueSnackbar("Failed to connect. Please try again.", {
          variant: "error",
        });
        throw err;
      }

      return new Promise((resolve, reject) => {
        // We can receive two different "completed" messages:
        // one from llm streaming activity completion and one canonical final completion.
        // settled ensures we resolve/reject only once.
        let settled = false;
        let accumulatedStream = "";
        let socket = null;
        const isSettled = () => settled;
        const cancelCurrentRun = () => {
          if (settled) return;
          markSettled();
          if (socket) {
            socket.onclose = null;
          }
          reject(new Error("Prompt improvement cancelled"));
        };
        const markSettled = () => {
          settled = true;
          clearGenerationTimeout();
          if (cancelRunRef.current === cancelCurrentRun) {
            cancelRunRef.current = null;
          }
        };
        cancelRunRef.current = cancelCurrentRun;
        const resetImprovementState = () => {
          clearGenerationTimeout();
          if (promptHistory.length) setCurrentPrompt(promptHistory.length - 1);
          setIsImprovingPrompt(false);
          setLoadingStage("");
          setStreamedText("");
        };
        const closeRequestSocket = () => {
          if (socket) {
            socket.onclose = null;
            socket.close?.();
            if (activeSocketRef.current === socket) {
              activeSocketRef.current = null;
            }
          }
        };
        const failImprovement = (message, err) => {
          if (settled) return;
          markSettled();
          resetImprovementState();
          setErrorMessage(message);
          enqueueSnackbar(message, { variant: "error" });
          closeRequestSocket();
          if (promptHistory.length > 0) {
            setCurrentPrompt(promptHistory.length - 1);
          }
          reject(err ?? new Error(message));
        };
        const armGenerationTimeout = () => {
          if (settled) return;
          clearGenerationTimeout();
          generationTimeoutRef.current = setTimeout(() => {
            failImprovement(
              "Prompt improvement timed out. Please try again.",
            );
          }, IMPROVE_PROMPT_TIMEOUT_MS);
        };
        const completeImprovement = (message, promptText) => {
          if (settled || !promptText) return;
          markSettled();
          setErrorMessage("");
          setStreamedText("");
          setLoadingStage("");
          setIsImprovingPrompt(false);
          const copy = [...promptHistory, promptText];
          setPromptHistory(copy);
          setCurrentPrompt(copy.length - 1);
          resolve(message);
        };

        armGenerationTimeout();

        // @ts-ignore
        socket = runPromptOverSocket({
          url: resolvedUrl,
          payload: {
            existing_prompt: data?.existingPrompt,
            improvement_requirements: data?.prompt,
            type: "improve_prompt",
          },
          onMessage: (data) => {
            if (settled) return;
            const wsData = data;
            // Surface top-level BE error frames (permission, workspace, etc.)
            // before the type filter so the spinner doesn't hang on 4003/4004.
            const handled = handleDirectPromptTerminal({
              wsData,
              expectedType: "improve_prompt",
              isSettled,
              markSettled,
              cleanup: () => {
                resetImprovementState();
                setErrorMessage(
                  wsData?.error ||
                    wsData?.message ||
                    "Failed to improve prompt",
                );
                closeRequestSocket();
              },
              reject,
              defaultMessage: "Failed to improve prompt",
            });
            if (handled) return;
            if (wsData?.type !== "improve_prompt") return;
            armGenerationTimeout();
            const generatePromptData = wsData;
            const current_activity = generatePromptData?.current_activity;
            if (current_activity) {
              setLoadingStage(current_activity);
            }
            const status = generatePromptData?.status;
            if (
              status === "running" &&
              current_activity === "generate_refined_prompt"
            ) {
              const chunk = generatePromptData?.chunk || "";
              accumulatedStream += chunk;
              setStreamedText((prev) => prev + chunk);
            } else if (status === "completed") {
              // Complete only on canonical final prompt, or final-stage chunk completion
              const isFinalCompletion =
                "prompt" in generatePromptData ||
                current_activity === "generate_refined_prompt";
              const promptText =
                generatePromptData?.prompt ||
                (current_activity === "generate_refined_prompt"
                  ? generatePromptData?.chunk || accumulatedStream
                  : "");
              if (promptText && String(promptText).trim()) {
                completeImprovement(data, promptText);
              } else if (isFinalCompletion) {
                failImprovement(
                  "Prompt improvement returned an empty result. Please try again.",
                );
              }
            }
          },
          onError: (err) => {
            failImprovement(
              typeof err === "string"
                ? err
                : "Failed to connect. Please try again.",
              err,
            );
          },
          onClose: (event) => {
            if (settled) return;
            const handled = handleAuthFailClose({
              event,
              isSettled,
              markSettled,
              cleanup: () => {
                resetImprovementState();
                setErrorMessage(authFailMessage(event));
              },
              reject,
            });
            if (handled) return;
            failImprovement(
              "Connection closed before prompt improvement completed. Please try again.",
              new Error("WebSocket closed before prompt improvement completed"),
            );
          },
        });
        activeSocketRef.current = socket;
      });
    },
    onSuccess: () => {
      pendingRequestRef.current = null;
      trackEvent(Events.promptImprovePromptClicked, {
        [PropertyName.promptId]: id,
      });
    },
    onError: (error, request) => {
      logger.error("Error generating prompt:", error);
      restoreFailedInstruction(request);
    },
  });

  // A failed run gave no answer to its instruction: take the message out of
  // the list and put its text back, so Improve can be pressed again.
  const restoreFailedInstruction = (request) => {
    // A closed drawer or a newer run owns the form now.
    if (pendingRequestRef.current !== request) return;
    pendingRequestRef.current = null;
    setFollowUpPrompts((prev) => prev.slice(0, -1));
    if (getValues("prompt")?.trim()) return;
    restoredInstructionRef.current = request.prompt;
    setValue("prompt", request.prompt, { shouldValidate: true });
  };

  // Closing takes the message and the history away while the window still
  // slides out: its form keeps the shape it had when it was open.
  const promptFieldRef = useRef(false);
  if (open)
    promptFieldRef.current = asksForPrompt && promptHistory.length === 0;
  const showPromptField = promptFieldRef.current;
  const promptMissing = showPromptField && !typedPrompt.trim();

  const hadnleImprovePrompt = (data) => {
    if (promptMissing) return;
    setErrorMessage("");
    setStreamedText("");
    setLoadingStage("generate_planning");
    setIsImprovingPrompt(true);
    const promptData = { ...data };
    if (promptHistory.length === 0) {
      promptData["existingPrompt"] = asksForPrompt
        ? typedPrompt.trim()
        : extractedPromptText;
    } else {
      promptData["existingPrompt"] = promptHistory[currentPrompt];
    }
    handleAppendPrompt(data?.prompt);
    reset();
    restoredInstructionRef.current = null;
    pendingRequestRef.current = promptData;
    improvePrompt(promptData);
    setShowImrpovedPrompt(true);

    //  clear previous timeout
    if (scrollTimeoutRef.current) {
      clearTimeout(scrollTimeoutRef.current);
      scrollTimeoutRef.current = null;
    }

    // Ensure scrolling happens after the DOM updates
    scrollTimeoutRef.current = setTimeout(() => {
      if (followUpMessagesContainerRef.current) {
        followUpMessagesContainerRef.current.scrollTo({
          top: followUpMessagesContainerRef.current.scrollHeight,
          behavior: "smooth",
        });
      }
    }, 0);
  };

  const handleAppendPrompt = (prompt) => {
    setFollowUpPrompts((prev) => [...prev, prompt]);
  };

  const handleClose = () => {
    pendingRequestRef.current = null;
    restoredInstructionRef.current = null;
    cancelRunRef.current?.();
    cancelRunRef.current = null;
    if (activeSocketRef.current) {
      activeSocketRef.current.onclose = null;
    }
    clearGenerationTimeout();
    closeActiveSocket();
    onClose();
    improvedPromptCloseClicked.current = false;
    setShowImrpovedPrompt(false);
    setOpenConfirmDialog(false);
    setFollowUpPrompts([]);
    setLoadingStage("");
    setStreamedText("");
    setErrorMessage("");
    setPromptHistory([]);
    setIsImprovingPrompt(false);
    setTypedPrompt("");
    reset();
  };

  const handleConfirmClose = () => {
    if (improvedPromptCloseClicked.current) {
      improvedPromptCloseClicked.current = false;
      setShowImrpovedPrompt(false);
      setOpenConfirmDialog(false);
    } else {
      handleClose();
    }
  };

  const handleSoftClose = () => {
    // Text that a failed run put back was sent already: closing does not ask
    // about it unless the person changed it.
    const hasNewInstruction =
      isValid && getValues("prompt") !== restoredInstructionRef.current;
    if (
      hasNewInstruction ||
      typedPrompt.trim() ||
      isImprovingPrompt ||
      promptHistory?.length > 0
    ) {
      setOpenConfirmDialog(true);
    } else {
      handleClose();
    }
  };

  const promptController = {
    hasNext: currentPrompt + 1 < promptHistory.length,
    hasPrevious: currentPrompt - 1 >= 0,
    onNext: () => {
      setCurrentPrompt((prev) =>
        prev + 1 < promptHistory.length ? prev + 1 : prev,
      );
    },
    onPrevious: () => {
      setCurrentPrompt((prev) => (prev - 1 >= 0 ? prev - 1 : prev));
    },
    copyCurrent: () => {
      navigator.clipboard.writeText(promptHistory[currentPrompt]);
      enqueueSnackbar("Prompt copied", { variant: "success" });
    },
    // Without a result (a failed first run) there is nothing to take over: the
    // message would be saved without its text.
    hasResult: Boolean(promptHistory[currentPrompt]),
    apply: () => {
      if (!promptHistory[currentPrompt]) return;
      onApplyPrompt(promptFor, promptHistory[currentPrompt]);
      handleConfirmClose();
    },
    isImprovingPrompt,
  };

  // show leave site warning when prompt is being generated
  useBeforeUnload(isImprovingPrompt || promptHistory?.length > 0);

  // cleanup scroll & generation timeouts on unmount (socket cleanup handled by useActiveSocket)
  useEffect(() => {
    return () => {
      clearGenerationTimeout();
      if (scrollTimeoutRef.current) {
        clearTimeout(scrollTimeoutRef.current);
        scrollTimeoutRef.current = null;
      }
    };
  }, []);

  return (
    <>
      <SideDrawer
        size={showImrpovedPrompt ? "lg" : "md"}
        open={open}
        onClose={handleSoftClose}
        PaperProps={{
          sx: {
            width: showImrpovedPrompt ? "min(1100px, 95vw)" : 550,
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
          sx={{ display: "flex", height: "100%", justifyContent: "flex-end" }}
        >
          <ImprovePromptFormLeft
            handleHideShowImprovePrompt={() => {
              setShowImrpovedPrompt(false);
            }}
            hadnleShowImprovedPrompt={() => setShowImrpovedPrompt(true)}
            handleClose={handleSoftClose}
            followUpMessagesContainerRef={followUpMessagesContainerRef}
            followUpPrompts={followUpPrompts}
            onSubmit={handleSubmit(hadnleImprovePrompt)}
            control={control}
            isImprovingPrompt={isImprovingPrompt}
            isValid={isValid && !promptMissing}
            promptText={typedPrompt}
            onPromptTextChange={showPromptField ? setTypedPrompt : undefined}
          />
          <Collapse in={showImrpovedPrompt} orientation="horizontal">
            <ImprovedPrompt
              variables={variables}
              handleClose={() => {
                improvedPromptCloseClicked.current = true;
                handleSoftClose();
              }}
              improvedPrompt={promptHistory[currentPrompt]}
              promptController={promptController}
              loadingStage={loadingStage}
              streamedText={streamedText}
              errorMessage={errorMessage}
            />
          </Collapse>
        </Box>
      </SideDrawer>
      <ConfirmDialog
        content="Are you sure you want to close? Your work will be lost"
        action={
          <Button
            variant="contained"
            color="error"
            size="small"
            onClick={handleConfirmClose}
          >
            Confirm
          </Button>
        }
        open={openConfirmDialog}
        onClose={() => {
          improvedPromptCloseClicked.current = false;
          setOpenConfirmDialog(false);
        }}
        title="Confirm Action"
        message="Are you sure you want to proceed?"
      />
    </>
  );
}

ImprovePromptDrawer.propTypes = {
  onClose: PropTypes.func.isRequired,
  open: PropTypes.bool.isRequired,
  variables: PropTypes.array,
  existingPrompt: PropTypes.string,
  onApplyPrompt: PropTypes.func,
  promptFor: PropTypes.number,
  askForPrompt: PropTypes.bool,
};
