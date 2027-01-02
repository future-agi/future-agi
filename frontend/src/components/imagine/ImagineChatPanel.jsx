import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  forwardRef,
} from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { createFalconStore } from "src/sections/falcon-ai/store/useFalconStore";
import { useFalconSocket } from "src/sections/falcon-ai/hooks/useFalconSocket";
import { createConversation } from "src/sections/falcon-ai/hooks/useFalconAPI";
import MessageList from "src/sections/falcon-ai/components/MessageList";
import ChatInput from "src/sections/falcon-ai/components/ChatInput";
import { ANSWER_TEXT } from "src/sections/falcon-ai/helpers/confirmation";
import { chatTitle } from "src/sections/falcon-ai/helpers/chatTitle";
import useImagineStore from "./useImagineStore";

/**
 * Compact Falcon chat panel embedded in the Imagine tab.
 * Creates a dedicated conversation with trace context.
 */
const ImagineChatPanel = forwardRef(function ImagineChatPanel(
  {
    viewKey,
    requestOwner,
    conversationKey,
    traceId,
    projectId,
    entityType = "trace",
    onWidgetRender,
    widgets,
    store: externalStore,
  },
  ref,
) {
  // Keep this Imagine panel's conversation, messages, and streaming state
  // isolated from the global Falcon sidebar store.
  const fallbackStore = useMemo(() => createFalconStore(), []);
  const panelStore = externalStore || fallbackStore;
  const currentConversationId = panelStore((s) => s.currentConversationId);
  const setCurrentConversation = panelStore((s) => s.setCurrentConversation);
  const addMessage = panelStore((s) => s.addMessage);
  const updateMessage = panelStore((s) => s.updateMessage);
  const setStreaming = panelStore((s) => s.setStreaming);
  const imagineConversationId = useImagineStore((s) =>
    s.getConversationId(conversationKey),
  );
  const setImagineConversationId = useImagineStore((s) => s.setConversationId);

  // Set while a send creates this panel's conversation, before its request
  // goes out.
  const creatingRef = useRef(false);
  // Track stopped runs so late frames from a stopped request are never stamped
  // onto the next request's trace/project.
  const stoppedRef = useRef(false);
  const stoppedMessageIdsRef = useRef(new Set());
  const { sendChat, sendAnswer, sendStop } = useFalconSocket({
    store: panelStore,
    onWidgetRender: (data) => {
      // Drop late frames from a stopped run.
      if (
        stoppedRef.current ||
        (data?.message_id && stoppedMessageIdsRef.current.has(data.message_id))
      ) {
        return;
      }
      // The conversation, trace and project of the last request this view's
      // chat sent. Its widgets keep that trace and project even when they
      // arrive after the drawer has moved to another trace, or are replayed
      // to the socket of a chat hidden and shown again.
      const request = useImagineStore.getState().getRequest(viewKey);
      // Only replies to a request this tab's chat sent: another drawer showing
      // the same unsaved view hears the same conversation, but not its replies.
      if (
        !request ||
        !requestOwner ||
        request.owner !== requestOwner ||
        data?.conversation_id !== request.conversationId
      )
        return;
      // Bind replies to the active request's server message_id once seen so
      // frames from an earlier run in the same conversation cannot bleed in.
      if (data?.message_id) {
        if (request.messageId && request.messageId !== data.message_id) {
          return;
        }
        if (!request.messageId) {
          useImagineStore.getState().setRequest(viewKey, {
            ...request,
            messageId: data.message_id,
          });
        }
      }
      onWidgetRender?.(data, {
        traceId: request.traceId,
        projectId: request.projectId,
      });
    },
  });

  const handleStop = useCallback(() => {
    stoppedRef.current = true;
    const activeMsgId = panelStore.getState().streamingMessageId;
    if (activeMsgId) {
      stoppedMessageIdsRef.current.add(activeMsgId);
    }
    const request = useImagineStore.getState().getRequest(viewKey);
    if (request?.messageId) {
      stoppedMessageIdsRef.current.add(request.messageId);
    }
    sendStop();
  }, [panelStore, sendStop, viewKey]);

  // When the imagine tab opens, switch this panel to its dedicated conversation
  // (or create one on first message)
  useEffect(() => {
    if (
      imagineConversationId &&
      imagineConversationId !== currentConversationId
    ) {
      setCurrentConversation(imagineConversationId);
    }
  }, [imagineConversationId, currentConversationId, setCurrentConversation]);

  // A view with no conversation yet opens on an empty panel chat, without
  // touching the global Falcon sidebar's thread or streaming flag. When the
  // same view switches projects while a request is still in flight, preserve
  // streaming so the in-flight lock stays intact.
  const prevViewKeyRef = useRef(null);
  useEffect(() => {
    const viewChanged = prevViewKeyRef.current !== viewKey;
    prevViewKeyRef.current = viewKey;
    if (imagineConversationId) return;
    if (!viewChanged && panelStore.getState().isStreaming) return;
    const { currentConversationId: shown, messages } = panelStore.getState();
    if (shown || messages.length) {
      setCurrentConversation(null);
      setStreaming(false);
    }
  }, [
    viewKey,
    imagineConversationId,
    panelStore,
    setCurrentConversation,
    setStreaming,
  ]);

  // `confirmation`: a click on Confirm or Cancel, {question_id, answer}.
  const handleSend = useCallback(
    async (text, confirmation) => {
      // One request at a time in this panel: replies are stamped with the trace
      // and project of the latest request, so a second one sent while this
      // panel is still answering would take over the first one's replies.
      if (creatingRef.current || panelStore.getState().isStreaming) {
        enqueueSnackbar(
          "Falcon is still answering. Wait for it to finish or stop it.",
          { variant: "info" },
        );
        return;
      }
      // Replies are shown only in their trace's project, so a request sent
      // before the host has loaded that project could never show its replies.
      if (!projectId) {
        enqueueSnackbar("This trace is still loading. Try again in a moment.", {
          variant: "info",
        });
        return;
      }

      let convId = imagineConversationId;

      if (!convId) {
        creatingRef.current = true;
        try {
          const resp = await createConversation(chatTitle(text), "imagine");
          convId = resp.result?.id || resp.id;
          setImagineConversationId(convId, conversationKey);
          setCurrentConversation(convId);
        } catch {
          return;
        } finally {
          creatingRef.current = false;
        }
      }

      // Ensure this panel is on the right conversation
      if (convId !== panelStore.getState().currentConversationId) {
        setCurrentConversation(convId);
      }

      const { takeAnswer, clearAttachedFiles } = panelStore.getState();
      if (
        confirmation &&
        !takeAnswer(confirmation.question_id, confirmation.answer)
      )
        return;

      stoppedRef.current = false;

      // Files in the message box wait for the next message, not for a click.
      const attachedFiles = confirmation
        ? []
        : panelStore.getState().attachedFiles;
      const userMsg = {
        id: `user-${Date.now()}`,
        role: "user",
        content: text,
        files: attachedFiles,
        created_at: new Date().toISOString(),
      };
      addMessage(userMsg);

      const assistantMsgId = `assistant-${Date.now()}`;
      addMessage({
        id: assistantMsgId,
        role: "assistant",
        content: "",
        created_at: new Date().toISOString(),
      });
      setStreaming(true, assistantMsgId);

      const TRACE_INSTRUCTION =
        "You are in IMAGINE mode — the user is building a custom visualization dashboard " +
        "for a specific trace. Your primary job is to: " +
        "1) Use get_trace/get_span tools to fetch trace data, " +
        "2) Analyze the data and decide what visualizations would be most helpful, " +
        "3) Call render_widget to create charts, tables, metrics cards, etc. in the user's view. " +
        "The trace ID is: " +
        traceId +
        ". Fetch it first, then build widgets.\n\n" +
        "CRITICAL: Use dataBinding instead of static config so views work across traces. " +
        "dataBinding examples:\n" +
        "- bar_chart: {dataBinding: {seriesFromSpans: {name: 'Latency', valuePath: 'latency_ms'}, categoryPath: 'name', labelFormat: '{name} ({observation_type})'}}\n" +
        "- pie_chart: {dataBinding: {groupBy: 'observation_type', aggregate: 'count'}}\n" +
        "- metric_card simple: {dataBinding: {valuePath: 'summary.totalDurationMs', valueFormat: '{value}ms'}}\n" +
        "- metric_card computed: {dataBinding: {compute: 'max(spans.latency_ms, observation_type=llm)', valueFormat: '{value}ms'}}\n" +
        "- metric_card overhead: {dataBinding: {compute: 'summary.totalDurationMs - max(spans.latency_ms, observation_type=llm)', valueFormat: '{value}ms'}}\n" +
        "  Aggregates: max/min/sum/avg/count(spans.field) with optional filter: max(spans.field, observation_type=llm)\n" +
        "- key_value: {dataBinding: {items: [{key: 'Trace ID', valuePath: 'trace.id'}, {key: 'Input', valuePath: 'rootSpan.input', format: 'truncate:80'}]}}\n" +
        "- data_table: {dataBinding: {rowsFromSpans: true, columns: [{field: 'name', headerName: 'Span'}, {field: 'latency_ms', headerName: 'Latency'}]}}\n" +
        "- markdown analysis: {dynamicAnalysis: {prompt: 'Summarize findings...', contextFields: ['summary', 'rootSpan.input']}}\n" +
        "Span fields: name, observation_type, latency_ms, total_tokens, status, model, input, output.\n" +
        "Summary fields: totalSpans, totalDurationMs, totalTokens, totalCost.\n" +
        "NEVER use static config with hardcoded values — ALWAYS use dataBinding or dynamicAnalysis.\n" +
        "For markdown analysis, use dynamicAnalysis so it re-runs on each trace.\n" +
        "For computed metrics (like overhead, LLM-only latency), use compute expressions.";

      const VOICE_INSTRUCTION =
        "You are in IMAGINE mode — the user is building a custom visualization dashboard " +
        "for a voice call. This is NOT a standard LLM trace — it's a phone/voice agent call " +
        "with a rich transcript, audio recordings, latency metrics, and cost breakdown.\n\n" +
        "The call ID is: " +
        traceId +
        ".\n\n" +
        "Available data in traceData.trace:\n" +
        "- transcript: array of {speaker_role, message/content, time, duration, startTimeSeconds, endTimeSeconds} — the full call conversation\n" +
        "- call_summary: AI-generated summary of the call\n" +
        "- recordings: audio URLs (stereo, mono, assistant, customer channels)\n" +
        "- provider: voice provider (e.g. vapi, retell, livekit)\n" +
        "- status: call completion status\n" +
        "- customerLatencyMetrics: {systemMetrics: {endpointing, transcriber, model, voice}} — pipeline latency in ms\n" +
        "- customerCostBreakdown: {llm: {cost, promptTokens, completionTokens}, stt: {cost}, tts: {cost}} — per-component costs\n" +
        "- evalOutputs: evaluation results (name → score/reason)\n\n" +
        "traceData.transcript is a shortcut to the transcript array.\n\n" +
        "Best widget types for voice calls:\n" +
        "- data_table with rowsFrom: show the transcript as a table\n" +
        "  {dataBinding: {rowsFrom: 'transcript', columns: [{field: 'speaker_role', headerName: 'Speaker'}, {field: 'message', headerName: 'Message'}, {field: 'duration', headerName: 'Duration (s)'}]}}\n" +
        "- pie_chart with groupFrom: speaker turn distribution\n" +
        "  {dataBinding: {groupFrom: 'transcript', groupBy: 'speaker_role', aggregate: 'count'}}\n" +
        "- bar_chart with seriesFrom: duration per turn\n" +
        "  {dataBinding: {seriesFrom: 'transcript', seriesConfig: {name: 'Duration', valuePath: 'duration'}, categoryPath: 'speaker_role'}}\n" +
        "- key_value: call metadata (provider, status, duration, ended reason)\n" +
        "  {dataBinding: {items: [{key: 'Provider', valuePath: 'trace.provider'}, {key: 'Summary', valuePath: 'trace.call_summary'}]}}\n" +
        "- metric_card: computed values\n" +
        "  {dataBinding: {compute: 'count(spans.name)', valueFormat: '{value} turns'}} or {dataBinding: {valuePath: 'trace.status'}}\n" +
        "- markdown with dynamicAnalysis: call quality assessment, agent behavior analysis, compliance check\n" +
        "  {dynamicAnalysis: {prompt: 'Analyze this voice call for quality issues. Focus on interruptions, silence gaps, and whether the agent followed the scenario.', contextFields: ['trace.call_summary', 'transcript']}}\n\n" +
        "CRITICAL: Use dataBinding / dynamicAnalysis — NEVER hardcode data values.\n" +
        "Voice calls typically have 0-1 observation spans, so span-based widgets will be mostly empty. " +
        "For transcript-based widgets use rowsFrom/seriesFrom/groupFrom: 'transcript'. " +
        "For call metadata use valuePath: 'trace.fieldName'. " +
        "Focus on transcript, latency metrics, cost breakdown, and AI analysis.";

      const context = {
        page: "imagine",
        entity_type: entityType,
        entity_id: traceId,
        // What the view shows now: Falcon can change or remove a widget only by
        // its id, and a saved view or an earlier message may have drawn it.
        widgets: (widgets ?? []).map(({ id, type, title }) => ({
          id,
          type,
          title,
        })),
        extra: {
          projectId,
          instruction:
            entityType === "voice" ? VOICE_INSTRUCTION : TRACE_INSTRUCTION,
        },
      };
      const { getRequest, setRequest } = useImagineStore.getState();
      const previousRequest = getRequest(viewKey);
      setRequest(viewKey, {
        conversationId: convId,
        traceId,
        projectId,
        owner: requestOwner,
        messageId: null,
      });
      const fileIds = attachedFiles.map((file) => file.id);
      const sent = confirmation
        ? sendAnswer(confirmation, convId, context)
        : sendChat(text, convId, context, fileIds);
      if (sent === false) {
        // The socket is not open, so nothing went out and no reply is this
        // request's: frames the reopened socket replays keep the request that
        // asked for them, and with nothing answering it resumes no run.
        setRequest(viewKey, previousRequest);
        setStreaming(false);
        updateMessage(assistantMsgId, {
          error: "Falcon isn't connected. Try again in a moment.",
        });
        enqueueSnackbar("Falcon isn't connected. Try again in a moment.", {
          variant: "warning",
        });
        return;
      }
      // Sent: the files are in the chat now. Unsent ones stay for "Ask again".
      if (!confirmation) clearAttachedFiles();
    },
    [
      viewKey,
      requestOwner,
      conversationKey,
      imagineConversationId,
      traceId,
      projectId,
      entityType,
      setImagineConversationId,
      setCurrentConversation,
      addMessage,
      updateMessage,
      setStreaming,
      sendChat,
      sendAnswer,
      panelStore,
      widgets,
    ],
  );

  const handleAnswer = useCallback(
    (question_id, answer) =>
      handleSend(ANSWER_TEXT[answer], { question_id, answer }),
    [handleSend],
  );

  // Expose send and panel state readers to parent via ref
  useImperativeHandle(
    ref,
    () => ({
      send: handleSend,
      getMessages: () => {
        const { currentConversationId: convId, messages } =
          panelStore.getState();
        const own = useImagineStore
          .getState()
          .getConversationId(conversationKey);
        return own && own === convId ? messages : [];
      },
    }),
    [handleSend, panelStore, conversationKey],
  );

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        borderTop: "1px solid",
        borderColor: "divider",
        bgcolor: "background.default",
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          px: 1.5,
          py: 0.75,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Iconify
          icon="solar:stars-minimalistic-linear"
          width={14}
          sx={{ color: "primary.main" }}
        />
        <Typography
          sx={{ fontSize: 11, fontWeight: 600, color: "text.primary" }}
        >
          Chat
        </Typography>
        <Typography sx={{ fontSize: 11, color: "text.disabled", ml: "auto" }}>
          Trace context attached
        </Typography>
      </Box>

      {/* Messages */}
      <Box sx={{ flex: 1, overflow: "auto", minHeight: 0 }}>
        <MessageList
          onQuickAction={handleSend}
          onAnswer={handleAnswer}
          store={panelStore}
        />
      </Box>

      {/* Input */}
      <Box sx={{ flexShrink: 0 }}>
        <ChatInput onSend={handleSend} onStop={handleStop} store={panelStore} />
      </Box>
    </Box>
  );
});

ImagineChatPanel.propTypes = {
  viewKey: PropTypes.string.isRequired,
  // This tab's token for its view's requests; see useImagineStore.viewOwners.
  requestOwner: PropTypes.string,
  conversationKey: PropTypes.string,
  traceId: PropTypes.string,
  projectId: PropTypes.string,
  entityType: PropTypes.oneOf(["trace", "voice"]),
  onWidgetRender: PropTypes.func,
  widgets: PropTypes.arrayOf(PropTypes.object),
  store: PropTypes.func,
};

export default ImagineChatPanel;
