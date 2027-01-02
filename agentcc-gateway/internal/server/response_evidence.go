package server

import (
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func (h *Handlers) buildStreamingMetadataChunk(rc *models.RequestContext, streamID string, streamCreated int64, usage *models.Usage) *models.StreamChunk {
	model := rc.ResolvedModel
	if model == "" && rc.Request != nil {
		model = rc.Request.Model
	}
	if streamID == "" {
		streamID = rc.RequestID
	}
	if streamCreated == 0 {
		streamCreated = time.Now().Unix()
	}

	var cost float64
	if rawCost, ok := rc.Metadata["cost"]; ok {
		if parsed, err := strconv.ParseFloat(rawCost, 64); err == nil {
			cost = parsed
		}
	}

	chunk := &models.StreamChunk{
		ID:      streamID,
		Object:  "chat.completion.chunk",
		Created: streamCreated,
		Model:   model,
		Choices: []models.StreamChoice{},
		Usage:   billedUsage(rc, usage),
	}
	if wantsStreamMetadata(rc) {
		chunk.AgentccMetadata = &models.AgentccStreamMetadata{
			Cost:      cost,
			LatencyMs: rc.Elapsed().Milliseconds(),
		}
	}
	return chunk
}

// wantsStreamMetadata reports whether the client asked for the gateway's
// metadata on a stream's final chunk (x-agentcc-include-metadata: 1 or true).
func wantsStreamMetadata(rc *models.RequestContext) bool {
	include := rc.RequestHeaders.Get("x-agentcc-include-metadata")
	return include == "1" || strings.EqualFold(include, "true")
}

// wantsFinalStreamChunk reports whether a stream ends with the gateway's
// final chunk, the one chunk with empty choices a client may get (OpenAI's
// streaming contract): only when the client asked for usage
// (stream_options.include_usage) or for the gateway's metadata, on chat and
// on /v1/completions. Without either, every chunk the client gets has a
// choice, so the usual SDK loop over choices[0] reaches [DONE], and the
// usage rides on the finish chunk (finishHold).
func wantsFinalStreamChunk(rc *models.RequestContext) bool {
	return rc.Flags.ClientIncludeUsage || wantsStreamMetadata(rc)
}

// clientGetsStreamChunk reports whether a chunk from the upstream goes to the
// client. A chunk with no choice (the upstream's usage chunk, which the
// gateway asks for on every chat stream, Azure's prompt_filter_results
// chunk, or another chunk with empty or null choices) does not: its usage
// is metered, and the client gets it once, on the gateway's final chunk when
// it asked for usage, else on the finish chunk (finishHold).
func clientGetsStreamChunk(chunk models.StreamChunk) bool {
	return len(chunk.Choices) > 0
}

// setAgentccHeaders writes the gateway's response headers (call-order step
// 19), then every header a lane set with rc.SetResponseHeader. The provider
// whose client timeout narrows x-agentcc-timeout-ms is the one rc names
// (servingProvider).
func (h *Handlers) setAgentccHeaders(w http.ResponseWriter, rc *models.RequestContext) {
	provider, _ := h.servingProvider(rc)
	h.setAgentccHeadersForProvider(w, rc, provider)
}

// setAgentccErrorHeaders is setAgentccHeaders for an error response: it
// never writes the edge cache headers (Cache-Control, Vary, ETag), so an
// error is never stored or revalidated at the edge.
func (h *Handlers) setAgentccErrorHeaders(w http.ResponseWriter, rc *models.RequestContext) {
	provider, _ := h.servingProvider(rc)
	h.setAgentccHeadersInternal(w, rc, provider, false)
}

// setAgentccHeadersForProvider is setAgentccHeaders for provider, the
// instance that served. Chat retries can switch between base and org
// instances with the same ID, so chat passes the successful instance rather
// than reconstructing it from routing metadata.
func (h *Handlers) setAgentccHeadersForProvider(w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider) {
	h.setAgentccHeadersInternal(w, rc, provider, len(rc.Errors) == 0)
}

func (h *Handlers) setAgentccHeadersInternal(w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider, includeEdgeCache bool) {
	h.observeHook(hookSetAgentccHeaders, rc)
	w.Header().Set("x-agentcc-provider", publicProviderLabel(rc, rc.Provider))
	// Which key paid for the call: the org's own provider key (byok), a
	// connected account (byos) or Future AGI credits (managed). A Console run
	// labels itself from this header.
	if mode := servedBillingMode(rc); mode != "" {
		w.Header().Set("x-agentcc-billing-mode", mode)
	}
	if rc.ResolvedModel != "" {
		w.Header().Set("x-agentcc-model-used", rc.ResolvedModel)
	}

	if reason := rc.Metadata[metadataErrorKey]; reason != "" {
		w.Header().Set("x-agentcc-metadata-error", reason)
	}

	latency := rc.Elapsed()
	w.Header().Set("x-agentcc-latency-ms", latencyString(latency))

	if !rc.Flags.CacheHit {
		if cost, ok := rc.Metadata["cost"]; ok {
			w.Header().Set("x-agentcc-cost", cost)
		}
	}
	if status, ok := rc.Metadata["cache_status"]; ok && status != "" {
		w.Header().Set("x-agentcc-cache", status)
	} else if rc.Flags.CacheHit {
		w.Header().Set("x-agentcc-cache", "hit")
	}
	if includeEdgeCache {
		if v := rc.Metadata["edge_cache_control"]; v != "" {
			w.Header().Set("Cache-Control", v)
		}
		if v := rc.Metadata["edge_cache_vary"]; v != "" {
			addVaryHeader(w.Header(), v)
		}
		if v := rc.Metadata["edge_cache_etag"]; v != "" {
			w.Header().Set("ETag", v)
		}
	}
	if rc.Flags.GuardrailTriggered {
		w.Header().Set("x-agentcc-guardrail-triggered", "true")
	}
	setGuardrailOutcomeHeaders(w.Header(), rc)
	if rc.Flags.FallbackUsed && !rc.Flags.CacheHit {
		w.Header().Set("x-agentcc-fallback-used", "true")
	}
	if strategy, ok := rc.Metadata["routing_strategy"]; ok {
		w.Header().Set("x-agentcc-routing-strategy", strategy)
	}
	setDropsHeader(w.Header(), rc.Metadata["translation_drops"])
	if timeout, ok := rc.Metadata["timeout_ms"]; ok {
		w.Header().Set("x-agentcc-timeout-ms", appliedTimeoutMs(provider, timeout))
	}

	// Advanced routing headers.
	if _, ok := rc.Metadata["provider_locked"]; ok {
		w.Header().Set("x-agentcc-provider-locked", rc.Metadata["provider_lock_target"])
	}
	if affinityProvider := rc.Metadata[metaPromptCacheAffinity]; affinityProvider != "" {
		w.Header().Set(headerPromptCacheAffinity, affinityProvider)
	}
	if tier, ok := rc.Metadata["complexity_tier"]; ok {
		w.Header().Set("x-agentcc-complexity-tier", tier)
	}

	// Managed models and auto routing.
	if v, ok := rc.Metadata["managed_credits_remaining"]; ok {
		w.Header().Set("x-agentcc-managed-credits-remaining", v)
	}
	setAutoDiagnosticHeaders(w.Header(), rc)

	// Credit headers for managed keys.
	if v, ok := rc.Metadata["credits_used"]; ok {
		w.Header().Set("x-agentcc-credits-used", v)
	}
	if v, ok := rc.Metadata["credits_remaining"]; ok {
		w.Header().Set("x-agentcc-credits-remaining", v)
	}

	// Rate limit headers.
	if v, ok := rc.Metadata["ratelimit_limit"]; ok {
		w.Header().Set("x-ratelimit-limit-requests", v)
	}
	if v, ok := rc.Metadata["ratelimit_remaining"]; ok {
		w.Header().Set("x-ratelimit-remaining-requests", v)
	}
	if v, ok := rc.Metadata["ratelimit_reset"]; ok {
		w.Header().Set("x-ratelimit-reset-requests", v)
	}

	h.finalizeBundleHeadersBeforeWrite(rc)
	rc.ApplyResponseHeaders(w.Header())
	setChargeEvidenceHeaders(w, rc)
}

// servedBillingMode is the billing mode the client is told. Metadata has byok
// for every call the org pays its provider for, which the cost, credit and
// budget rules read; a call on a connected account is byos here. A fallback hop
// after the account's attempt keeps its own mode.
func servedBillingMode(rc *models.RequestContext) string {
	mode := rc.Metadata["billing_mode"]
	if id := rc.Metadata["account_pool_id"]; mode == billingBYOK && id != "" {
		if own, known := accountPoolOutcomeOwner(rc, id); own || !known {
			return billingBYOS
		}
	}
	return mode
}

func setAutoDiagnosticHeaders(h http.Header, rc *models.RequestContext) {
	if v, ok := rc.Metadata["auto_model"]; ok && v != "" {
		h.Set("x-agentcc-auto-model", v)
		h.Set("x-agentcc-auto-tier", rc.Metadata["auto_task_tier"])
		h.Set("x-agentcc-auto-reason", rc.Metadata["auto_reason"])
	}
}

// Guardrail outcome headers (contract K3): on an answer a check triggered on
// without blocking it, the strongest action taken (warn, else log) and the
// names of the checks that triggered.
const (
	headerGuardrailAction     = "X-Agentcc-Guardrail-Action"
	headerGuardrailsTriggered = "X-Agentcc-Guardrails-Triggered"
)

// setGuardrailOutcomeHeaders writes the guardrail outcome headers from
// rc.GuardrailResults: x-agentcc-guardrail-action is warn when any check
// warned, else log (a check that logged, or one that rewrote the request
// and let it through); x-agentcc-guardrails-triggered is the checks' names,
// sorted, each once, comma-separated. A block writes neither: the client
// gets the 403 guardrail_error, which names the check. With no result it
// does nothing and allocates nothing.
func setGuardrailOutcomeHeaders(h http.Header, rc *models.RequestContext) {
	shown := func(r models.GuardrailResult) bool { return !r.LogOnly }
	if !slices.ContainsFunc(rc.GuardrailResults, shown) {
		return
	}
	action := "log"
	names := make([]string, 0, len(rc.GuardrailResults))
	for _, r := range rc.GuardrailResults {
		if !shown(r) {
			continue
		}
		switch r.Action {
		case "block":
			return
		case "warn":
			action = "warn"
		}
		if r.Name != "" {
			names = append(names, r.Name)
		}
	}
	slices.Sort(names)
	names = slices.Compact(names)
	h[headerGuardrailAction] = []string{action}
	h[headerGuardrailsTriggered] = []string{strings.Join(names, ",")}
}

func latencyString(d time.Duration) string {
	return strconv.FormatInt(d.Milliseconds(), 10)
}

func addVaryHeader(headers http.Header, value string) {
	existingTokens := make(map[string]struct{})
	for _, existing := range headers.Values("Vary") {
		for _, part := range strings.Split(existing, ",") {
			if token := strings.ToLower(strings.TrimSpace(part)); token != "" {
				existingTokens[token] = struct{}{}
			}
		}
	}
	var toAdd []string
	for _, part := range strings.Split(value, ",") {
		token := strings.TrimSpace(part)
		if token == "" {
			continue
		}
		lower := strings.ToLower(token)
		if _, seen := existingTokens[lower]; seen {
			continue
		}
		existingTokens[lower] = struct{}{}
		toAdd = append(toAdd, token)
	}
	if len(toAdd) > 0 {
		headers.Add("Vary", strings.Join(toAdd, ", "))
	}
}
