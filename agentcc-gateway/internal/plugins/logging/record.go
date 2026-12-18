package logging

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/capability"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/credentials"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/payloads"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// Whose words a request log's error message is (the log entry's
// error_source).
const (
	// errorSourceProvider: a provider's own error answer, which an adapter
	// parsed from the provider's response. Its message can be the provider's
	// text.
	errorSourceProvider = "provider"
	// errorSourceClient: the caller ended the request.
	errorSourceClient = "client"
	// errorSourceGateway: every other error, in the gateway's own words: its
	// refusals, timeouts and checks, and its account of a provider that
	// answered badly or not at all.
	errorSourceGateway = "gateway"
)

// errorSource is whose words the request's last error is. A provider's own
// answer is marked where an adapter parsed it (APIError.ProviderStatus, or
// ProviderRejected for an error envelope); UpstreamStatus is not that mark,
// since the gateway also sets it on failures it words itself. The caller ended
// the request when call_end says so (a call that was sent) or the last error
// is a cancelled context.
func errorSource(rc *models.RequestContext, lastErr error) string {
	if rc.Metadata["call_end"] == "client_cancelled" || errors.Is(lastErr, context.Canceled) {
		return errorSourceClient
	}
	var apiErr *models.APIError
	if errors.As(lastErr, &apiErr) && (apiErr.ProviderStatus > 0 || apiErr.ProviderRejected) {
		return errorSourceProvider
	}
	return errorSourceGateway
}

// errorCategory distinguishes gateway enforcement from provider failures.
// Provider evidence takes precedence because a provider can reuse a gateway
// refusal code. Unlike errorSource, the category does not describe who wrote
// the error message.
func errorCategory(apiErr *models.APIError, source string) string {
	// OME-1804: model-level and policy/content refusals (e.g. OpenRouter HTTP 403
	// "Model ... is banned") are not provider outages and must be excluded from
	// upstream provider health failure counts.
	if routing.IsModelOrPolicyRefusal(apiErr) {
		return ""
	}
	if source == errorSourceProvider || apiErr.UpstreamStatus > 0 || apiErr.ProviderStatus > 0 {
		return "provider"
	}
	if apiErr.Status != http.StatusTooManyRequests {
		return ""
	}
	switch apiErr.Code {
	case "budget_exceeded", "org_budget_exceeded", "budget_throttled", "usage_paused", "managed_spend_velocity":
		return "budget"
	case "rate_limit_exceeded", "token_rate_limit_exceeded":
		return "rate_limit"
	default:
		return ""
	}
}

// TraceRecord captures a snapshot of a request's lifecycle for logging.
type TraceRecord struct {
	RequestID string    `json:"request_id"`
	TraceID   string    `json:"trace_id"`
	Timestamp time.Time `json:"timestamp"`

	// Request metadata.
	Model         string `json:"model"`
	ResolvedModel string `json:"resolved_model,omitempty"`
	Provider      string `json:"provider"`
	IsStream      bool   `json:"is_stream"`
	UserID        string `json:"user_id,omitempty"`
	SessionID     string `json:"session_id,omitempty"`
	RequestOrigin string `json:"request_origin,omitempty"`

	// Auth context.
	AuthKeyID    string `json:"auth_key_id,omitempty"`
	AuthKeyName  string `json:"auth_key_name,omitempty"`
	AuthKeyOwner string `json:"auth_key_owner,omitempty"`

	// Response metrics.
	StatusCode         int    `json:"status_code"`
	LatencyMs          int64  `json:"latency_ms"`
	PromptTokens       int    `json:"prompt_tokens"`
	CachedPromptTokens int    `json:"cached_prompt_tokens,omitempty"`
	CompletionTokens   int    `json:"completion_tokens"`
	TotalTokens        int    `json:"total_tokens"`
	FinishReason       string `json:"finish_reason,omitempty"`
	NativeFinishReason string `json:"native_finish_reason,omitempty"`

	// Pipeline flags.
	CacheHit           bool `json:"cache_hit"`
	FallbackUsed       bool `json:"fallback_used"`
	GuardrailTriggered bool `json:"guardrail_triggered"`
	ShortCircuited     bool `json:"short_circuited"`
	Timeout            bool `json:"timeout"`

	// Pipeline timings.
	Timings map[string]int64 `json:"timings,omitempty"` // stage name → microseconds

	// Error context.
	ErrorMessage  string `json:"error_message,omitempty"`
	ErrorCode     string `json:"error_code,omitempty"`
	ErrorCategory string `json:"error_category,omitempty"`
	// ErrorFromUpstream is APIError.UpstreamStatus > 0. The openai and azure
	// adapters set it when they pass a provider's own error.code through, and
	// models.ErrUpstreamProvider sets it on every error it makes with a
	// nonzero status; the request log leaves ErrorCode out for these
	// (flusher.go). It does not mark every provider error: on this release
	// the anthropic, gemini, bedrock and cohere adapters' parsed errors and
	// the speech relay's refusals leave it false, with their provider_ codes.
	ErrorFromUpstream bool `json:"-"`
	// ErrorSource says whose words ErrorMessage is (errorSource): "provider",
	// "client" or "gateway"; "" when the request has no error.
	ErrorSource string `json:"error_source,omitempty"`

	// Optional bodies.
	RequestBody      *models.ChatCompletionRequest  `json:"request_body,omitempty"`
	ResponseBody     *models.ChatCompletionResponse `json:"response_body,omitempty"`
	RequestBodyJSON  json.RawMessage                `json:"request_body_json,omitempty"`
	ResponseBodyJSON json.RawMessage                `json:"response_body_json,omitempty"`

	RequestHeaders map[string][]string `json:"request_headers,omitempty"`

	// Guardrail results — structured details of each triggered guardrail check.
	GuardrailResults []models.GuardrailResult `json:"guardrail_results,omitempty"`

	// Custom metadata.
	Metadata map[string]string `json:"metadata,omitempty"`
}

// answerUsage is the usage of the request's answer: the served answer's, or
// that of an answer a post-stage check withheld, which the provider still
// gave and counted (models.RequestContext.WithheldUsage). Nil when neither.
func answerUsage(rc *models.RequestContext) *models.Usage {
	if rc.Response != nil {
		return rc.Response.Usage
	}
	return rc.WithheldUsage
}

// buildRecord constructs a TraceRecord from a RequestContext.
func buildRecord(rc *models.RequestContext, cfg config.RequestLoggingConfig) TraceRecord {
	rec := TraceRecord{
		RequestID: rc.RequestID,
		TraceID:   rc.TraceID,
		Timestamp: rc.StartTime,

		Model:         rc.Model,
		ResolvedModel: rc.ResolvedModel,
		Provider:      rc.Provider,
		IsStream:      rc.IsStream,
		UserID:        rc.UserID,
		SessionID:     rc.SessionID,
		RequestOrigin: rc.RequestOrigin(),

		LatencyMs: rc.Elapsed().Milliseconds(),

		CacheHit:           rc.Flags.CacheHit,
		FallbackUsed:       rc.Flags.FallbackUsed,
		GuardrailTriggered: rc.Flags.GuardrailTriggered || rc.Flags.GuardrailMonitored,
		ShortCircuited:     rc.Flags.ShortCircuited,
		Timeout:            rc.Flags.Timeout,
	}

	// Auth context from metadata.
	rec.AuthKeyID = rc.Metadata["auth_key_id"]
	rec.AuthKeyName = rc.Metadata["auth_key_name"]
	rec.AuthKeyOwner = rc.Metadata["auth_key_owner"]

	// Response metrics.
	if rc.Response != nil {
		rec.StatusCode = 200
		if len(rc.Response.Choices) > 0 {
			rec.FinishReason = rc.Response.Choices[0].FinishReason
			rec.NativeFinishReason = rc.Response.Choices[0].NativeFinishReason
		}
	}
	if u := answerUsage(rc); u != nil {
		rec.PromptTokens = u.PromptTokens
		rec.CachedPromptTokens = u.CachedTokens()
		rec.CompletionTokens = u.CompletionTokens
		rec.TotalTokens = u.TotalTokens
	}
	if rec.StatusCode == 0 {
		switch rc.EndpointType {
		case "embedding":
			if rc.EmbeddingResponse != nil {
				rec.StatusCode = 200
			}
		case "image":
			if rc.ImageResponse != nil {
				rec.StatusCode = 200
			}
		case "speech_relay", "transcription_relay":
			// The session ran; a failed dial or upgrade records its error below.
			rec.StatusCode = 200
		case "speech", "speech_stream":
			if rc.Metadata["response_content_type"] != "" {
				rec.StatusCode = 200
			}
		case "transcription":
			if rc.TranscriptionResp != nil {
				rec.StatusCode = 200
			}
		case "translation":
			if rc.TranslationResp != nil {
				rec.StatusCode = 200
			}
		case "rerank":
			if rc.RerankResponse != nil {
				rec.StatusCode = 200
			}
		case "search":
			if rc.SearchResponse != nil {
				rec.StatusCode = 200
			}
		case "ocr":
			if rc.OCRResponse != nil {
				rec.StatusCode = 200
			}
		case "decision":
			if rc.DecisionResponse != nil {
				rec.StatusCode = 200
			}
		case "anthropic_count_tokens", "genai_count_tokens", "genai_embed", "assistants", "vector_stores", "files":
			// The handler passes the provider's answer through as it is (or,
			// for the Files API, serves it from the gateway's file store), so
			// rc holds no answer: it records the status it answered with,
			// the provider's own when the provider refused the call. A
			// count's tokens stay 0 here (it consumes none); the count is in
			// the metadata (models.CountedTokensMetadataKey).
			if status, err := strconv.Atoi(rc.Metadata[models.ResponseStatusMetadataKey]); err == nil && status > 0 {
				rec.StatusCode = status
			}
		}
	}
	// A capability call keeps its response on the core's call record, not on
	// rc.
	if rec.StatusCode == 0 {
		if call, ok := capability.CallOf(rc); ok && call.Response() != nil {
			rec.StatusCode = 200
		}
	}
	if rec.ResolvedModel == "" && rec.StatusCode > 0 {
		rec.ResolvedModel = rc.Model
	}

	// Determine status code from errors. The record reaches the request log,
	// the trace record and the request.trace line.
	if len(rc.Errors) > 0 {
		lastErr := rc.Errors[len(rc.Errors)-1]
		rec.ErrorSource = errorSource(rc, lastErr)
		var apiErr *models.APIError
		if errors.As(lastErr, &apiErr) {
			rec.StatusCode = apiErr.Status
			rec.ErrorCategory = errorCategory(apiErr, rec.ErrorSource)
			// A provider's parsed error body is built without a constructor,
			// so its text and its code, which can be the provider's own, are
			// redacted here.
			rec.ErrorMessage = rc.RedactForLog(models.RedactCredentials(apiErr.Message))
			rec.ErrorCode = models.RedactCredentials(apiErr.Code)
			rec.ErrorFromUpstream = apiErr.UpstreamStatus > 0
			if rc.EndpointType == "decision" {
				// A vendor's error text can quote the decision's content back;
				// the code and status say what happened.
				rec.ErrorMessage = http.StatusText(apiErr.Status)
			}
			// The client went away during the call: the gateway's account of
			// the broken call (a 502) is not what happened to the request.
			if rec.ErrorSource == errorSourceClient {
				rec.StatusCode = 499
				rec.ErrorCode = "client_cancelled"
			}
		} else if errors.Is(lastErr, context.Canceled) {
			rec.StatusCode = 499
			rec.ErrorCode = "client_cancelled"
			rec.ErrorMessage = rc.RedactForLog(lastErr.Error())
		} else {
			if rec.StatusCode == 0 {
				rec.StatusCode = 500
			}
			// Not an APIError, so not redacted by its constructor: a
			// transport failure names the URL it called, which can carry
			// the provider's key.
			rec.ErrorMessage = rc.RedactForLog(models.RedactCredentials(lastErr.Error()))
		}
	}

	if rc.Flags.Timeout && rec.StatusCode == 0 {
		rec.StatusCode = 408
	}

	// Client-initiated cancellation (stream or non-stream) logs 499 client_cancelled
	// rather than 502/504 so aborts never inflate gateway error rates.
	clientCancelled := rc.Metadata["call_end"] == "client_cancelled" || rc.Metadata["stream_outcome"] == "cancelled"
	if !clientCancelled && len(rc.Errors) > 0 {
		clientCancelled = errors.Is(rc.Errors[len(rc.Errors)-1], context.Canceled)
	}
	if clientCancelled && (rec.StatusCode == 0 || rec.StatusCode == http.StatusOK || rec.StatusCode == 408 || rec.StatusCode == 500 || rec.StatusCode == 502 || rec.StatusCode == 504) {
		rec.StatusCode = 499
		rec.Timeout = false
		rec.ErrorCode = "client_cancelled"
		if rec.ErrorMessage == "" {
			rec.ErrorMessage = "client cancelled request"
		}
	}

	// Copy timings.
	if len(rc.Timings) > 0 {
		rec.Timings = make(map[string]int64, len(rc.Timings))
		for k, v := range rc.Timings {
			rec.Timings[k] = v.Microseconds()
		}
	}

	// Copy metadata without credentials: the caller's gateway key is held
	// under "authorization", and caller and key metadata are free-form.
	rec.Metadata = models.ExportMetadata(rc.Metadata)
	// An answer an output check withheld: the provider answered and the
	// request was priced, but the client got the check's refusal. The mark
	// is set on the record's own copy (rc is read-only here) and tells it
	// from a request refused before the provider was called. A caller cannot
	// set the name: request metadata drops it (caller_metadata.go). Only a
	// provider's answer is marked: an answer the gateway gave itself before
	// any provider call (a cache hit, or another pre-plugin's answer) that
	// the check refused is a plain guardrail block.
	if rc.Flags.AnswerRefused && !rc.Flags.CacheHit && !rc.Flags.ShortCircuited {
		if rec.Metadata == nil {
			rec.Metadata = make(map[string]string, 1)
		}
		rec.Metadata["answer_withheld"] = "true"
	}

	// Guardrail results.
	if len(rc.GuardrailResults) > 0 {
		rec.GuardrailResults = make([]models.GuardrailResult, len(rc.GuardrailResults))
		copy(rec.GuardrailResults, rc.GuardrailResults)
	}

	// Optional bodies.
	if cfg.IncludeBodies {
		rec.RequestBody = rc.Request
		rec.ResponseBody = rc.Response
		rec.RequestBodyJSON, rec.ResponseBodyJSON = payloads.ForEndpoint(rc)
		if rc.EndpointType == "responses" && rec.StatusCode >= http.StatusBadRequest {
			// A failed Responses call contributes metrics, not a response body.
			rec.ResponseBody, rec.ResponseBodyJSON = nil, nil
		}
		if rc.RequestHeaders != nil {
			rec.RequestHeaders = sanitizeHeaders(rc.RequestHeaders)
		}
	}

	// A decision always logs its summary — question IDs and types, the state's
	// size, the answers and usage — and its full bodies only where bodies are
	// recorded and privacy mode allows them.
	if rc.EndpointType == "decision" {
		rec.RequestBodyJSON, rec.ResponseBodyJSON = payloads.ForEndpoint(rc)
		if cfg.IncludeBodies && decisionBodiesAllowed(rc) {
			rec.RequestBodyJSON, rec.ResponseBodyJSON = payloads.DecisionBodies(rc)
		}
	}

	return rec
}

// decisionBodiesAllowed reports whether privacy mode lets a decision's full
// bodies into the log. Any privacy setting keeps them out: the redactor walks
// chat messages, not a decision's state.
func decisionBodiesAllowed(rc *models.RequestContext) bool {
	return rc.Metadata["org_privacy_enabled"] != "true" && rc.Metadata["org_privacy_mode"] == "" && rc.Metadata["privacy_mode"] == ""
}

// redactRecord applies privacy redaction to message content in the trace record.
// It creates shallow copies of request/response to avoid mutating the live objects.
func redactRecord(rec TraceRecord, r *privacy.Redactor, perKeyMode string) TraceRecord {
	if rec.RequestBody != nil {
		redactedReq := *rec.RequestBody
		redactedReq.Messages = redactMessages(rec.RequestBody.Messages, r, perKeyMode)
		rec.RequestBody = &redactedReq
	}

	if rec.ResponseBody != nil {
		redactedResp := *rec.ResponseBody
		redactedResp.Choices = redactChoices(rec.ResponseBody.Choices, r, perKeyMode)
		rec.ResponseBody = &redactedResp
	}

	return rec
}

func redactMessages(msgs []models.Message, r *privacy.Redactor, mode string) []models.Message {
	if len(msgs) == 0 {
		return msgs
	}

	out := make([]models.Message, len(msgs))
	for i, m := range msgs {
		out[i] = redactMessage(m, r, mode)
	}
	return out
}

func redactChoices(choices []models.Choice, r *privacy.Redactor, mode string) []models.Choice {
	if len(choices) == 0 {
		return choices
	}

	out := make([]models.Choice, len(choices))
	for i, c := range choices {
		out[i] = c
		out[i].Message = redactMessage(c.Message, r, mode)
	}
	return out
}

func redactMessage(m models.Message, r *privacy.Redactor, mode string) models.Message {
	if len(m.Content) > 0 {
		m.Content = redactContent(m.Content, r, mode)
	}
	if m.Refusal != nil {
		refusal := r.RedactForMode(*m.Refusal, mode)
		m.Refusal = &refusal
	}
	if m.Audio != nil {
		audio := *m.Audio
		audio.Transcript = r.RedactForMode(audio.Transcript, mode)
		// A pattern cannot inspect encoded audio, and its reusable ID can
		// retrieve it. Never keep either in a privacy-redacted body.
		if r.ShouldRedact() || mode == privacy.ModeFull || mode == privacy.ModePatterns {
			if audio.Data != "" {
				audio.Data = "[REDACTED]"
			}
			if audio.ID != "" {
				audio.ID = "[REDACTED]"
			}
		}
		m.Audio = &audio
	}
	if len(m.ToolCalls) > 0 {
		m.ToolCalls = append([]models.ToolCall(nil), m.ToolCalls...)
		for i := range m.ToolCalls {
			tc := &m.ToolCalls[i]
			tc.ID = r.RedactForMode(tc.ID, mode)
			tc.Function.Name = r.RedactForMode(tc.Function.Name, mode)
			tc.Function.Arguments = redactToolArguments(tc.Function.Arguments, r, mode)
		}
	}
	return m
}

// sanitizeHeaders is h as the request log keeps it: the value of every
// credential header (credentials.IsHeader, the list the trace export never
// exports) or credential-shaped name (models.IsCredentialMetadataKey) is
// "***", so the log shows that the header was sent and never what it held.
// x-agentcc-provider-key, an internal caller's own provider key for one
// decision call (models.ProviderKeyHeader), is named here as well, so no
// change to the credential word rules can ever log it.
func sanitizeHeaders(h map[string][]string) map[string][]string {
	out := make(map[string][]string, len(h))
	for k, v := range h {
		if credentials.IsHeader(k) || strings.EqualFold(k, models.ProviderKeyHeader) || models.IsCredentialMetadataKey(k) {
			out[k] = []string{"***"}
		} else {
			out[k] = v
		}
	}
	return out
}

func redactContent(content json.RawMessage, r *privacy.Redactor, mode string) json.RawMessage {
	var s string
	if err := json.Unmarshal(content, &s); err == nil {
		redacted := r.RedactForMode(s, mode)
		b, _ := json.Marshal(redacted)
		return b
	}

	var parts []map[string]any
	if err := json.Unmarshal(content, &parts); err == nil {
		for _, part := range parts {
			if part["type"] != "text" {
				continue
			}
			text, ok := part["text"].(string)
			if !ok {
				continue
			}
			part["text"] = r.RedactForMode(text, mode)
		}
		b, _ := json.Marshal(parts)
		return b
	}

	return content
}
