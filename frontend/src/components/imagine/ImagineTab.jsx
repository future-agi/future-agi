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
import useImagineStore, { mergeWidgetUpdate } from "./useImagineStore";
import { createFalconStore } from "src/sections/falcon-ai/store/useFalconStore";
import WidgetCanvas from "./WidgetCanvas";
import ImagineChatPanel from "./ImagineChatPanel";
import SuggestedPrompts from "./SuggestedPrompts";
import {
  consolidateAnalysisPrompts,
  stripTraceContent,
} from "./consolidatePrompts";
import { showsInView } from "./widgetOrigin";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";

// Applies one Falcon widget event to a tab's widgets. A widget whose content
// comes with the event is stamped with the trace and project its request was
// sent for (`source`); an update that leaves the content in place keeps the
// content's stamp.
function applyWidgetEvent(widgets, data, source) {
  const action = data?.action || "add";
  const stamp = (widget) => ({ ...widget, _source: source });
  if (action === "replace_all") {
    return (data.widgets || (data.widget ? [data.widget] : [])).map(stamp);
  }
  const incoming = data?.widget;
  if (!incoming) return widgets;
  if (action === "remove") {
    return widgets.filter((w) => w.id !== incoming.id);
  }
  if (action === "update") {
    return widgets.map((w) => {
      if (w.id !== incoming.id) return w;
      const updated = mergeWidgetUpdate(w, incoming);
      return "config" in incoming
        ? stamp(updated)
        : { ...updated, _source: w._source };
    });
  }
  // Add, or replace the widget with the same id
  const next = stamp(incoming);
  return widgets.some((w) => w.id === next.id)
    ? widgets.map((w) => (w.id === next.id ? next : w))
    : [...widgets, next];
}

// Falcon's messages are read per panel via chatRef.current.getMessages().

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
  canSave = true,
}) {
  // Each tab keeps its own widgets, so two drawers open at once never show
  // each other's. A saved view is known by its id; an unsaved draft by the
  // reset that started it.
  const draftId = useImagineStore((s) => s.draftId);
  const viewKey = savedViewId ?? `draft-${draftId}`;
  // A draft another open tab is showing is that tab's: this one starts empty.
  const viewWidgets = () => {
    if (savedViewId) return savedWidgets ?? [];
    const { viewOwners, getDraft } = useImagineStore.getState();
    if (viewOwners[viewKey]?.mounted) return [];
    return getDraft(draftId, { projectId, traceId }) ?? [];
  };
  const [widgets, setWidgets] = useState(viewWidgets);
  const [shownViewKey, setShownViewKey] = useState(viewKey);
  // Install the opened view's widgets, an empty view's included, in the same
  // render that opens it, so its analysis never runs on the previous view's.
  if (shownViewKey !== viewKey) {
    setShownViewKey(viewKey);
    setWidgets(viewWidgets());
  }
  const [chatWidth, setChatWidth] = useState(360);
  const [showChat, setShowChat] = useState(!readOnly);

  const chatRef = useRef(null);
  // Each ImagineTab owns an isolated Falcon store so opening or toggling chat
  // preserves its own thread and never mutates the global Falcon sidebar.
  const panelStore = useMemo(() => createFalconStore(), []);
  const { mutate: createSavedView, isPending: isSaving } =
    useCreateSavedView(projectId);
  // The server refuses a Viewer a saved view and an analysis of its own.
  const isViewer = !useCanStartRuns();
  // Nor may a Viewer start a conversation: without a stored one the chat has
  // nowhere to send. It stays shut, also when the view before this one had it
  // open.
  const chatOff = isViewer && !savedConversationId;
  const chatOpen = showChat && !chatOff;

  // This tab's claim on its view's requests (see useImagineStore.viewOwners),
  // and whether it holds the view's own token or, opened beside another tab
  // showing the same view, one of its own.
  const [owner, setOwner] = useState({
    viewKey: null,
    token: null,
    ownsView: false,
  });
  useEffect(() => {
    const { claimViewOwner, releaseViewOwner } = useImagineStore.getState();
    const token = claimViewOwner(viewKey);
    const holdsView =
      useImagineStore.getState().viewOwners[viewKey]?.token === token;
    setOwner({ viewKey, token, ownsView: holdsView });
    return () => releaseViewOwner(viewKey, token);
  }, [viewKey]);
  // The claim is the previous view's in the render that opens another view,
  // until this tab claims the one it opened.
  const requestOwner = owner.viewKey === viewKey ? owner.token : null;
  const ownsView = owner.viewKey === viewKey && owner.ownsView;
  // Scope each Falcon conversation to this drawer instance, view, and project.
  const conversationKey = `${projectId ?? ""}::${viewKey}::${requestOwner ?? "pending"}`;

  // An unsaved draft survives its host remounting this tab on the same trace
  // and project, without leaking to another trace or project.
  useEffect(() => {
    if (!savedViewId && ownsView) {
      useImagineStore
        .getState()
        .keepDraft(draftId, widgets, { projectId, traceId });
    }
  }, [savedViewId, draftId, widgets, ownsView, projectId, traceId]);

  // What this view shows and saves: one rule for both, so a save never writes
  // a widget the view did not show. See widgetOrigin.showsInView.
  const shownWidgets = useMemo(
    () =>
      widgets.filter((widget) =>
        showsInView(widget, {
          traceId,
          projectId,
          saved: Boolean(savedViewId),
        }),
      ),
    [widgets, traceId, projectId, savedViewId],
  );

  // A saved view brings its own conversation, or none, scoped to this drawer
  // and project so chatting on it never continues another drawer's or project's thread.
  useEffect(() => {
    if (savedViewId && requestOwner) {
      useImagineStore
        .getState()
        .setConversationId(savedConversationId ?? null, conversationKey);
    }
  }, [savedViewId, savedConversationId, requestOwner, conversationKey]);

  // Falcon's widgets for a request this tab's chat sent, with the trace and
  // project that request was sent for.
  const handleWidgetRender = useCallback((data, source) => {
    setWidgets((prev) => applyWidgetEvent(prev, data, source));
  }, []);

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

  // Messages from this tab's own chat store, or none while it holds another
  // conversation, so a save never folds another view's chat into its prompts.
  const getOwnMessages = useCallback(() => {
    const { currentConversationId, messages } = panelStore.getState();
    const own = useImagineStore.getState().getConversationId(conversationKey);
    return own && own === currentConversationId ? messages : [];
  }, [panelStore, conversationKey]);

  // Auto-generate a name from widget titles + first user message
  const suggestedName = useMemo(() => {
    const titles = shownWidgets.map((w) => w.title).filter(Boolean);
    if (titles.length) {
      return titles.slice(0, 3).join(", ");
    }
    const messages = getOwnMessages();
    const firstUserMsg = messages.find((m) => m.role === "user")?.content;
    if (firstUserMsg) return firstUserMsg;
    return `Imagine View — ${new Date().toLocaleDateString()}`;
  }, [shownWidgets, getOwnMessages]);

  const handleSaveClick = useCallback(
    (e) => {
      if (!shownWidgets.length) {
        enqueueSnackbar("Nothing to save — build some visualizations first", {
          variant: "info",
        });
        return;
      }
      setSaveName(suggestedName);
      setSaveAnchorEl(e.currentTarget);
    },
    [shownWidgets, suggestedName],
  );

  const handleSaveConfirm = useCallback(() => {
    if (!projectId) {
      enqueueSnackbar("Cannot save — project context is missing", {
        variant: "error",
      });
      setSaveAnchorEl(null);
      return;
    }
    if (!shownWidgets.length) {
      enqueueSnackbar("Nothing to save — build some visualizations first", {
        variant: "info",
      });
      setSaveAnchorEl(null);
      return;
    }
    const name = saveName.trim() || suggestedName;
    const consolidatedWidgets = stripTraceContent(
      consolidateAnalysisPrompts(shownWidgets, getOwnMessages()),
    );

    createSavedView(
      {
        project_id: projectId,
        name,
        tab_type: "imagine",
        config: {
          widgets: consolidatedWidgets,
          conversation_id: useImagineStore
            .getState()
            .getConversationId(conversationKey),
        },
      },
      {
        onSuccess: (res) => {
          enqueueSnackbar("View saved as new tab", { variant: "success" });
          setSaveAnchorEl(null);
          // The new view's id, so the host can open it
          onSaved?.(res?.data?.result?.id);
        },
        onError: () => {
          enqueueSnackbar("Failed to save view", { variant: "error" });
        },
      },
    );
  }, [
    saveName,
    suggestedName,
    shownWidgets,
    projectId,
    createSavedView,
    onSaved,
  ]);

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
          width={29}
          sx={{ color: "common.white" }}
        />
      </Box>

      <Typography fontSize={11} fontWeight={600} color="text.primary">
        Imagine with AI
      </Typography>

      <Typography
        fontSize={11}
        color="text.secondary"
        textAlign="center"
        maxWidth={360}
        lineHeight={1.6}
      >
        Describe what you want to see and AI will build interactive
        visualizations from your trace data — charts, tables, graphs, anything.
      </Typography>

      {!chatOff && (
        <SuggestedPrompts
          onSelect={handlePromptSelect}
          prompts={suggestedPrompts}
        />
      )}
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
        {canSave && (
          <ViewerLock
            locked={isViewer}
            title={viewerCant("save or share views")}
          >
            <ButtonBase
              onClick={handleSaveClick}
              disabled={isViewer || isSaving || !shownWidgets.length}
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
                px: 1,
                py: 0.25,
                borderRadius: "4px",
                border: "1px solid",
                borderColor: "border.hover",
                fontSize: 11,
                fontWeight: 500,
                color:
                  shownWidgets.length && !isViewer
                    ? "text.primary"
                    : "text.disabled",
                "&:hover": {
                  bgcolor: "action.hover",
                  borderColor: "border.active",
                },
              }}
            >
              <Iconify icon="solar:diskette-linear" width={13} />
              {isSaving ? "Saving..." : "Save View"}
            </ButtonBase>
          </ViewerLock>
        )}

        {/* Falcon toggle */}
        <ViewerLock
          locked={chatOff}
          title={viewerCant("build views with Imagine")}
        >
          <ButtonBase
            onClick={() => setShowChat((prev) => !prev)}
            disabled={chatOff}
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.5,
              px: 1,
              py: 0.25,
              borderRadius: "4px",
              border: "1px solid",
              borderColor: chatOpen ? "primary.main" : "divider",
              fontSize: 11,
              fontWeight: 500,
              color: chatOpen ? "primary.main" : "text.secondary",
              bgcolor: chatOpen ? "action.hover" : "transparent",
              "&:hover": {
                bgcolor: chatOpen ? "action.selected" : "action.hover",
              },
              "&.Mui-disabled": { color: "text.disabled" },
            }}
          >
            <Iconify icon="solar:stars-minimalistic-linear" width={13} />
            Chat
          </ButtonBase>
        </ViewerLock>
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
            widgets={shownWidgets}
            traceData={traceData}
            emptyState={emptyState}
            traceId={traceId}
            projectId={projectId}
            savedViewId={savedViewId}
            onSaveView={
              !savedViewId && canSave && !isViewer ? handleSaveClick : undefined
            }
            canRerun={!isViewer}
          />
        </Box>

        {/* Chat panel — right side, toggleable */}
        {chatOpen && (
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
              {/* One panel per view: replies to a request from the
                  previous view never reach this one */}
              <ImagineChatPanel
                key={viewKey}
                viewKey={viewKey}
                requestOwner={requestOwner}
                conversationKey={conversationKey}
                ref={chatRef}
                store={panelStore}
                traceId={traceId}
                projectId={projectId}
                entityType={entityType}
                onWidgetRender={handleWidgetRender}
                widgets={shownWidgets}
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
              fontSize: 11,
              fontWeight: 600,
              color: "text.primary",
              fontFamily: "'IBM Plex Sans', sans-serif",
            }}
          >
            Save view
          </Typography>
          <Typography
            sx={{
              fontSize: 11,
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
                fontSize: 11,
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
  canSave: PropTypes.bool,
};
