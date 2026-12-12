import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  forwardRef,
} from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import { useFalconSocket } from "src/sections/falcon-ai/hooks/useFalconSocket";
import { createConversation } from "src/sections/falcon-ai/hooks/useFalconAPI";
import MessageList from "src/sections/falcon-ai/components/MessageList";
import ChatInput from "src/sections/falcon-ai/components/ChatInput";
import useImagineStore from "./useImagineStore";

/**
 * Compact Falcon chat panel embedded in the Imagine tab.
 * Creates a dedicated conversation with trace context.
 */
const ImagineChatPanel = forwardRef(function ImagineChatPanel(
  {
    viewKey,
    requestOwner,
    traceId,
    projectId,
    entityType = "trace",
    onWidgetRender,
  },
  ref,
) {
  const currentConversationId = useFalconStore((s) => s.currentConversationId);
  const setCurrentConversation = useFalconStore(
    (s) => s.setCurrentConversation,
  );
  const addMessage = useFalconStore((s) => s.addMessage);
  const updateMessage = useFalconStore((s) => s.updateMessage);
  const setStreaming = useFalconStore((s) => s.setStreaming);
  const imagineConversationId = useImagineStore((s) => s.conversationId);
  const setImagineConversationId = useImagineStore((s) => s.setConversationId);

  // Set while a send creates this panel's conversation, before its request
  // goes out.
  const creatingRef = useRef(false);
  const { sendChat, sendStop } = useFalconSocket({
    onWidgetRender: (data) => {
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
      onWidgetRender?.(data, {
        traceId: request.traceId,
        projectId: request.projectId,
      });
    },
  });

  // When the imagine tab opens, switch to its dedicated conversation
  // (or create one on first message)
  useEffect(() => {
    if (
      imagineConversationId &&
      imagineConversationId !== currentConversationId
    ) {
      setCurrentConversation(imagineConversationId);
    }
  }, [imagineConversationId, currentConversationId, setCurrentConversation]);

  // A view with no conversation yet opens on an empty chat, not on the thread
  // Falcon showed before, and stops waiting on that thread's reply, which
  // this chat no longer shows.
  useEffect(() => {
    if (imagineConversationId) return;
    const { currentConversationId: shown, messages } =
      useFalconStore.getState();
    if (shown || messages.length) {
      setCurrentConversation(null);
      setStreaming(false);
    }
  }, [imagineConversationId, setCurrentConversation, setStreaming]);

  const handleSend = useCallback(
    async (text) => {
      // One request at a time, as the chat input allows: replies are stamped
      // with the trace and project of the latest request, so a second one
      // sent while the first is still answering (a suggested prompt after
      // stepping to another trace) would take over the first one's replies.
      if (creatingRef.current || useFalconStore.getState().isStreaming) {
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
          const resp = await createConversation(text.slice(0, 50), "imagine");
          convId = resp.result?.id || resp.id;
          setImagineConversationId(convId);
          setCurrentConversation(convId);
        } catch {
          return;
        } finally {
          creatingRef.current = false;
        }
      }

      // Ensure we're on the right conversation
      if (convId !== useFalconStore.getState().currentConversationId) {
        setCurrentConversation(convId);
      }

      const userMsg = {
        id: `user-${Date.now()}`,
        role: "user",
        content: text,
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
        "A span that lists input or output under content_unavailable holds only a shortened preview of it: " +
        "do not analyze or quote that preview as the content; bound widgets show 'Full content unavailable' for it.\n" +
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
      });
      if (sendChat(text, convId, context) === false) {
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
      }
    },
    [
      viewKey,
      requestOwner,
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
    ],
  );

  // Expose send function to parent via ref
  useImperativeHandle(ref, () => ({ send: handleSend }), [handleSend]);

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
          width={16}
          sx={{ color: "primary.main" }}
        />
        <Typography
          sx={{ fontSize: 12, fontWeight: 600, color: "text.primary" }}
        >
          Chat
        </Typography>
        <Typography sx={{ fontSize: 12, color: "text.disabled", ml: "auto" }}>
          Trace context attached
        </Typography>
      </Box>

      {/* Messages */}
      <Box sx={{ flex: 1, overflow: "auto", minHeight: 0 }}>
        <MessageList onQuickAction={handleSend} />
      </Box>

      {/* Input */}
      <Box sx={{ flexShrink: 0 }}>
        <ChatInput onSend={handleSend} onStop={sendStop} />
      </Box>
    </Box>
  );
});

ImagineChatPanel.propTypes = {
  viewKey: PropTypes.string.isRequired,
  // This tab's token for its view's requests; see useImagineStore.viewOwners.
  requestOwner: PropTypes.string,
  traceId: PropTypes.string,
  projectId: PropTypes.string,
  entityType: PropTypes.oneOf(["trace", "voice"]),
  onWidgetRender: PropTypes.func,
};

export default ImagineChatPanel;
