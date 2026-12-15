import { isLiveKitProvider } from "src/sections/agents/constants";
export const fmtWpm = (n) => {
  if (n == null || !Number.isFinite(n)) return "—";
  return String(Math.round(n));
};

// A call's per-call metrics as the API reports them; these win over figures
// worked out from the transcript.
export const apiMetricsOf = (data) => ({
  turnCount: data?.turn_count,
  talkRatio: data?.talk_ratio,
  agentTalkPercentage: data?.agent_talk_percentage,
  avgAgentLatencyMs: data?.avg_agent_latency_ms ?? data?.avg_agent_latency,
  userWpm: data?.user_wpm,
  botWpm: data?.bot_wpm,
  userInterruptionCount: data?.user_interruption_count,
  aiInterruptionCount: data?.ai_interruption_count,
  avgStopTimeAfterInterruptionMs: data?.avg_stop_time_after_interruption,
  // A chat call's length; its turns carry no times to work it out from.
  durationSeconds: data?.duration_seconds,
  ttfwMs: data?.ttfw_ms ?? data?.call_metadata?.ttfw_ms ?? null,
  mediaConnectedOffsetMs:
    data?.media_connected_offset_ms ??
    data?.call_metadata?.media_connected_offset_ms ??
    null,
});

// The analytics of a simulated call, from its call-execution detail.
export const simulateAnalyticsProps = (data) => ({
  transcript: data?.transcript,
  latencies: data?.customer_latency_metrics?.system_metrics,
  analysisSummary: data?.call_summary,
  costBreakdown: data?.customer_cost_breakdown,
  isLiveKit: isLiveKitProvider(data?.provider),
  apiMetrics: apiMetricsOf(data),
});
