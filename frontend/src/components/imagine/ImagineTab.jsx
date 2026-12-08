import React, {
  useState,
  useCallback,
  useEffect,
  useRef,
  useMemo,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Divider,
  Popover,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "notistack";
import { useCreateSavedView } from "src/api/project/saved-views";
import useImagineStore from "./useImagineStore";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import WidgetCanvas from "./WidgetCanvas";
import ImagineChatPanel from "./ImagineChatPanel";
import SuggestedPrompts from "./SuggestedPrompts";
import {
  consolidateAnalysisPrompts,
  withoutAnalysisContent,
} from "./consolidatePrompts";
import { viewKeyOf } from "./imagineViews";

const NO_WIDGETS = [];

/**
 * Imagine with AI — horizontal split tab inside the trace detail drawer.
 * Left: Widget canvas (rendered visualizations)
 * Right: Falcon chat panel (toggleable)
 */
export default function ImagineTab({
  traceId,
  projectId,
  traceData,
  readOnly,
  savedViewId,
  savedWidgets,
  savedConversationId,
  onSaved,
  entityType = "trace",
  suggestedPrompts,
}) {
  // This tab's own view's widgets. The store keeps each view's apart, so a
  // drawer open on another view never shows or replaces them.
  const viewKey = viewKeyOf(savedViewId);
  const widgets = useImagineStore((s) => s.viewWidgets[viewKey] ?? NO_WIDGETS);
  const [chatWidth, setChatWidth] = useState(360);
  const [showChat, setShowChat] = useState(!readOnly);

  const chatRef = useRef(null);
  const { mutate: createSavedView, isPending: isSaving } =
    useCreateSavedView(projectId);

  // Open this tab's view. The store outlives the tab (it unmounts while
  // another drawer tab is shown) and keeps Falcon's changes to each view, so a
  // view starts from its saved widgets only while it holds none.
  useEffect(() => {
    const store = useImagineStore.getState();
    // The chat moves to this view's own conversation, or to none for a view
    // saved without one, so a message never continues another view's thread.
    if (
      store.conversationViewKey !== viewKey ||
      (!store.conversationId && savedConversationId)
    ) {
      const previous = store.conversationId;
      store.openViewConversation(viewKey, savedConversationId || null);
      const falcon = useFalconStore.getState();
      if (
        previous &&
        !savedConversationId &&
        falcon.currentConversationId === previous
      ) {
        falcon.setCurrentConversation(null);
      }
    }
    if (!widgets.length && savedWidgets?.length) {
      store.setViewWidgets(viewKey, savedWidgets);
    }
  }, [viewKey, savedWidgets, savedConversationId, widgets.length]);

  // Handle prompt chip selection — sends directly to chat
  const handlePromptSelect = useCallback((text) => {
    setShowChat(true);
    // Small delay to let chat panel mount if it was hidden
    setTimeout(() => {
      chatRef.current?.send(text);
    }, 100);
  }, []);

  // Horizontal resize handler
  const handleResizeStart = useCallback(
    (e) => {
      e.preventDefault();
      const startX = e.clientX;
      const startW = chatWidth;
      const onMove = (moveE) => {
        const diff = startX - moveE.clientX;
        setChatWidth(Math.max(280, Math.min(600, startW + diff)));
      };
      const onUp = () => {
        document.removeEventListener("mousemove", onMove);
        document.removeEventListener("mouseup", onUp);
        document.body.style.cursor = "";
        document.body.style.userSelect = "";
      };
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", onUp);
    },
    [chatWidth],
  );

  // --- Save View popover ---
  const [saveAnchorEl, setSaveAnchorEl] = useState(null);
  const [saveName, setSaveName] = useState("");

  // Auto-generate a name from widget titles + first user message
  const suggestedName = useMemo(() => {
    const titles = widgets.map((w) => w.title).filter(Boolean);
    if (titles.length) {
      return titles.slice(0, 3).join(", ");
    }
    const messages = useFalconStore.getState().messages;
    const firstUserMsg = messages.find((m) => m.role === "user")?.content;
    if (firstUserMsg) return firstUserMsg;
    return `Imagine View — ${new Date().toLocaleDateString()}`;
  }, [widgets]);

  const handleSaveClick = useCallback(
    (e) => {
      if (!widgets.length) {
        enqueueSnackbar("Nothing to save — build some visualizations first", {
          variant: "info",
        });
        return;
      }
      setSaveName(suggestedName);
      setSaveAnchorEl(e.currentTarget);
    },
    [widgets, suggestedName],
  );

  const handleSaveConfirm = useCallback(() => {
    if (!projectId) {
      enqueueSnackbar("Cannot save — project context is missing", {
        variant: "error",
      });
      setSaveAnchorEl(null);
      return;
    }
    const name = saveName.trim() || suggestedName;
    const messages = useFalconStore.getState().messages;
    // A saved view's analysis runs on each trace it is opened on: save the
    // prompts, not the analysis Falcon wrote for this or another trace.
    const consolidatedWidgets = withoutAnalysisContent(
      consolidateAnalysisPrompts(widgets, messages),
    );

    createSavedView(
      {
        project_id: projectId,
        name,
        tab_type: "imagine",
        config: {
          widgets: consolidatedWidgets,
          conversation_id: useImagineStore.getState().conversationId,
        },
      },
      {
        onSuccess: (response) => {
          enqueueSnackbar("View saved as new tab", { variant: "success" });
          setSaveAnchorEl(null);
          // The drawer opens the new view, where its analysis can run.
          onSaved?.(response?.data?.result?.id ?? null);
        },
        onError: () => {
          enqueueSnackbar("Failed to save view", { variant: "error" });
        },
      },
    );
  }, [saveName, suggestedName, widgets, projectId, createSavedView, onSaved]);

  // Empty state with suggested prompts
  const emptyState = (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 2,
        px: 3,
      }}
    >
      <Box
        sx={{
          width: 64,
          height: 64,
          borderRadius: "50%",
          background: "linear-gradient(135deg, #7B56DB 0%, #1ABCFE 100%)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          opacity: 0.8,
        }}
      >
        <Iconify
          icon="solar:stars-minimalistic-linear"
          width={32}
          sx={{ color: "common.white" }}
        />
      </Box>

      <Typography fontSize={12} fontWeight={600} color="text.primary">
        Imagine with AI
      </Typography>

      <Typography
        fontSize={12}
        color="text.secondary"
        textAlign="center"
        maxWidth={360}
        lineHeight={1.6}
      >
        Describe what you want to see and AI will build interactive
        visualizations from your trace data — charts, tables, graphs, anything.
      </Typography>

      <SuggestedPrompts
        onSelect={handlePromptSelect}
        prompts={suggestedPrompts}
      />
    </Box>
  );

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        overflow: "hidden",
      }}
    >
      {/* Toolbar — Save View + Falcon toggle */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "flex-end",
          gap: 0.75,
          px: 1.5,
          py: 0.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
          minHeight: 36,
        }}
      >
        {/* Save View */}
        <ButtonBase
          onClick={handleSaveClick}
          disabled={isSaving || !widgets.length}
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            px: 1,
            py: 0.25,
            borderRadius: "4px",
            border: "1px solid",
            borderColor: "border.hover",
            fontSize: 12,
            fontWeight: 500,
            color: widgets.length ? "text.primary" : "text.disabled",
            "&:hover": {
              bgcolor: "action.hover",
              borderColor: "border.active",
            },
          }}
        >
          <Iconify icon="solar:diskette-linear" width={14} />
          {isSaving ? "Saving..." : "Save View"}
        </ButtonBase>

        {/* Falcon toggle */}
        <ButtonBase
          onClick={() => setShowChat((prev) => !prev)}
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            px: 1,
            py: 0.25,
            borderRadius: "4px",
            border: "1px solid",
            borderColor: showChat ? "primary.main" : "divider",
            fontSize: 12,
            fontWeight: 500,
            color: showChat ? "primary.main" : "text.secondary",
            bgcolor: showChat ? "action.hover" : "transparent",
            "&:hover": {
              bgcolor: showChat ? "action.selected" : "action.hover",
            },
          }}
        >
          <Iconify icon="solar:stars-minimalistic-linear" width={14} />
          Chat
        </ButtonBase>
      </Box>

      {/* Main content — horizontal split: canvas left, chat right */}
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "row",
          overflow: "hidden",
          minHeight: 0,
        }}
      >
        {/* Widget Canvas — takes remaining space */}
        <Box sx={{ flex: 1, minWidth: 0, overflow: "hidden" }}>
          <WidgetCanvas
            widgets={widgets}
            traceData={traceData}
            emptyState={emptyState}
            chatRef={chatRef}
            traceId={traceId}
            projectId={projectId}
            savedViewId={savedViewId}
          />
        </Box>

        {/* Chat panel — right side, toggleable */}
        {showChat && (
          <>
            {/* Resizable vertical divider */}
            <Box
              onMouseDown={handleResizeStart}
              sx={{
                width: 6,
                cursor: "col-resize",
                flexShrink: 0,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                borderLeft: "1px solid",
                borderColor: "divider",
                "&:hover": { bgcolor: "action.hover" },
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  flexDirection: "column",
                  gap: "3px",
                  opacity: 0.4,
                }}
              >
                {[0, 1, 2, 3, 4].map((i) => (
                  <Box
                    key={i}
                    sx={{
                      width: 3,
                      height: 3,
                      borderRadius: "50%",
                      bgcolor: "text.disabled",
                    }}
                  />
                ))}
              </Box>
            </Box>

            {/* Chat panel */}
            <Box sx={{ width: chatWidth, flexShrink: 0, overflow: "hidden" }}>
              <ImagineChatPanel
                ref={chatRef}
                traceId={traceId}
                projectId={projectId}
                savedViewId={savedViewId}
                entityType={entityType}
              />
            </Box>
          </>
        )}
      </Box>

      {/* Save View popover — anchored to the Save View button */}
      <Popover
        open={Boolean(saveAnchorEl)}
        anchorEl={saveAnchorEl}
        onClose={() => setSaveAnchorEl(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            sx: {
              width: 320,
              borderRadius: "8px",
              p: 1,
              mt: 0.5,
            },
          },
        }}
      >
        <Box sx={{ px: 0.5, py: 0.25 }}>
          <Typography
            sx={{
              fontSize: 12,
              fontWeight: 600,
              color: "text.primary",
              fontFamily: "'IBM Plex Sans', sans-serif",
            }}
          >
            Save view
          </Typography>
          <Typography
            sx={{
              fontSize: 12,
              color: "text.secondary",
              fontFamily: "'IBM Plex Sans', sans-serif",
              mt: 0.25,
            }}
          >
            This view will adapt to any trace you open.
          </Typography>
        </Box>

        <Divider sx={{ my: 1 }} />

        <Box sx={{ px: 0.5, py: 0.25 }}>
          <TextField
            fullWidth
            size="small"
            placeholder="View name"
            value={saveName}
            onChange={(e) => setSaveName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && saveName.trim()) handleSaveConfirm();
            }}
            autoFocus
            InputProps={{
              sx: {
                fontSize: 12,
                fontFamily: "'IBM Plex Sans', sans-serif",
                borderRadius: "4px",
              },
            }}
          />
        </Box>

        <Divider sx={{ mt: 1.5, mb: 0.5 }} />

        <Box
          sx={{
            display: "flex",
            justifyContent: "flex-end",
            gap: 1,
            px: 0.5,
            pb: 0.5,
          }}
        >
          <Button
            size="small"
            variant="outlined"
            onClick={() => setSaveAnchorEl(null)}
            sx={{
              borderColor: "divider",
              color: "text.primary",
            }}
          >
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            onClick={handleSaveConfirm}
            disabled={!saveName.trim() || isSaving}
            sx={{
              fontFamily: "'IBM Plex Sans', sans-serif",
              ...(saveName.trim()
                ? {}
                : {
                    bgcolor: "text.disabled",
                    color: "background.paper",
                    "&:hover": { bgcolor: "text.disabled" },
                  }),
              "&.Mui-disabled": {
                bgcolor: "text.disabled",
                color: "background.paper",
              },
            }}
          >
            {isSaving ? "Saving..." : "Save view"}
          </Button>
        </Box>
      </Popover>
    </Box>
  );
}

ImagineTab.propTypes = {
  traceId: PropTypes.string,
  projectId: PropTypes.string,
  traceData: PropTypes.object,
  readOnly: PropTypes.bool,
  savedViewId: PropTypes.string,
  savedWidgets: PropTypes.array,
  savedConversationId: PropTypes.string,
  onSaved: PropTypes.func,
  entityType: PropTypes.oneOf(["trace", "voice"]),
  suggestedPrompts: PropTypes.array,
};
