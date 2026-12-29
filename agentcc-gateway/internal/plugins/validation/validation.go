package validation

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	defaultDeprecationWarnWindow = 10 * time.Minute
	maxDeprecationWarnEntries    = 4096
)

type deprecationWarnKey struct {
	orgID string
	model string
}

// Plugin validates requests against model capabilities and limits
// before they reach the provider: the gateway's model database, with the
// request's org's Model Database overrides on top (SetTenantStore).
type Plugin struct {
	modelDB        func() *modeldb.ModelDB
	enabled        bool
	tenantStore    *tenant.Store
	warnMu         sync.RWMutex
	warnLastLogged map[deprecationWarnKey]time.Time
	warnWindow     time.Duration
	maxWarnEntries int
	now            func() time.Time
}

// New creates a new validation plugin.
func New(enabled bool, modelDBGetter func() *modeldb.ModelDB) *Plugin {
	return &Plugin{
		modelDB:        modelDBGetter,
		enabled:        enabled,
		warnWindow:     defaultDeprecationWarnWindow,
		maxWarnEntries: maxDeprecationWarnEntries,
		now:            time.Now,
	}
}

// shouldWarnDeprecation rate-limits deprecation warnings to at most once per
// (org, model) within warnWindow using a bounded map so high-RPS traffic to a
// deprecated model does not saturate logging or grow memory without bound.
func (p *Plugin) shouldWarnDeprecation(orgID, model string) bool {
	window := p.warnWindow
	if window <= 0 {
		window = defaultDeprecationWarnWindow
	}
	nowFn := p.now
	if nowFn == nil {
		nowFn = time.Now
	}
	now := nowFn()
	key := deprecationWarnKey{orgID: orgID, model: model}

	p.warnMu.RLock()
	last, seen := p.warnLastLogged[key]
	p.warnMu.RUnlock()
	if seen && now.Sub(last) < window {
		return false
	}

	p.warnMu.Lock()
	defer p.warnMu.Unlock()
	if p.warnLastLogged == nil {
		p.warnLastLogged = make(map[deprecationWarnKey]time.Time)
	}
	if last, seen = p.warnLastLogged[key]; seen && now.Sub(last) < window {
		return false
	}
	limit := p.maxWarnEntries
	if limit <= 0 {
		limit = maxDeprecationWarnEntries
	}
	if len(p.warnLastLogged) >= limit {
		for k, ts := range p.warnLastLogged {
			if now.Sub(ts) >= window {
				delete(p.warnLastLogged, k)
			}
		}
		if len(p.warnLastLogged) >= limit {
			clear(p.warnLastLogged)
		}
	}
	p.warnLastLogged[key] = now
	return true
}

func (p *Plugin) Name() string  { return "validation" }
func (p *Plugin) Priority() int { return 35 } // After quota (33) and guardrails (34), before tool policy (36) and cache (37).

// ProcessRequest validates the request against model capabilities.
func (p *Plugin) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled {
		return pipeline.ResultContinue()
	}

	// The org's own limits and capability switches come first: they
	// apply whether or not the model database knows the model.
	ov := p.orgOverride(rc)
	if ov != nil && rc.Request != nil {
		if apiErr := checkOrgOverride(rc, ov); apiErr != nil {
			return pipeline.ResultError(apiErr)
		}
	}

	db := p.modelDB()
	if db == nil {
		return pipeline.ResultContinue()
	}

	info, ok := db.Get(rc.Model)
	if !ok {
		// Unknown model — let the provider handle it.
		return pipeline.ResultContinue()
	}
	orgInputLimit := false
	if ov != nil {
		// The org's switches and limits replace the database's for its calls:
		// a switch it turned on lets through what the database would refuse.
		info = orgdb.Apply(info, info.ID, ov)
		orgInputLimit = orgdb.MaxInputTokens(ov) > 0
	}

	// Check deprecation — always attach metadata, rate-limit log warnings.
	if info.DeprecationDate != "" {
		rc.Metadata["model_deprecated"] = info.DeprecationDate
		orgID := rc.Metadata[tenant.MetadataKeyOrgID]
		if p.shouldWarnDeprecation(orgID, rc.Model) {
			slog.Warn("model is deprecated",
				"org_id", orgID,
				"model", rc.Model,
				"deprecation_date", info.DeprecationDate,
				"request_id", rc.RequestID,
			)
		}
	}

	// Skip capability check for non-chat requests (embeddings, images, etc.)
	// where rc.Request is nil.
	if rc.Request == nil {
		return pipeline.ResultContinue()
	}
	if reason, ok := info.Capabilities.ValidateRequest(rc.Request); !ok {
		return pipeline.ResultError(&models.APIError{
			Status:  http.StatusBadRequest,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "model_capability_error",
			Message: reason,
		})
	}

	// Estimate input tokens for sanity check. An org's own input limit was
	// checked exactly (checkOrgOverride), not with this margin.
	if info.MaxInputTokens > 0 && rc.Request != nil && !orgInputLimit {
		estimated := estimateTokens(rc.Request)
		if estimated > 0 {
			// Only block on clear violations (1.5x over limit).
			if estimated > int(float64(info.MaxInputTokens)*1.5) {
				// 413 Payload Too Large is the correct status for a
				// client-side size problem. Returning 500 here misled
				// callers into treating size issues as provider outages
				// and kicking retry loops that never succeed.
				return pipeline.ResultError(&models.APIError{
					Status:  http.StatusRequestEntityTooLarge,
					Type:    models.ErrTypeInvalidRequest,
					Code:    "input_too_large",
					Message: "estimated input tokens significantly exceed model limit",
				})
			}
			// Warn if approaching limit (95%).
			if estimated > int(float64(info.MaxInputTokens)*0.95) {
				rc.Metadata["input_token_warning"] = "approaching model input limit"
				slog.Warn("request approaching model input limit",
					"model", rc.Model,
					"estimated_tokens", estimated,
					"max_input_tokens", info.MaxInputTokens,
					"request_id", rc.RequestID,
				)
			}
		}
	}

	// Store model limits in metadata for response headers.
	if info.MaxOutputTokens > 0 {
		rc.Metadata["model_max_output_tokens"] = strconv.Itoa(info.MaxOutputTokens)
	}

	return pipeline.ResultContinue()
}

// ProcessResponse is a no-op for the validation plugin.
func (p *Plugin) ProcessResponse(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// estimateTokens gives a rough token count from message content.
// Uses ~4 chars per token as a conservative heuristic for text.
//
// For multimodal content blocks (image_url, input_audio, file) the raw
// base64 payload is NOT representative of real token usage — providers
// tokenize media by modality (e.g. Gemini at ~32 tokens/sec of audio,
// ~258 tokens per 1024-pixel image tile). Counting the base64 bytes as
// if they were text explodes the estimate — a 5-minute audio clip
// ( ≈6 MB base64 ) gets estimated at ~1.5M tokens and blows the 1.5x
// safety threshold, so the request is falsely rejected with
// “input_too_large“ before the provider ever sees it.
//
// When we detect structured content (a JSON array of content parts),
// we tally text parts at 4 chars/token and attribute a modest fixed
// budget per media block instead of the base64 length. Legacy string
// content is handled via the old char-count path.
func estimateTokens(req *models.ChatCompletionRequest) int {
	totalBytes := 0
	for _, msg := range req.RequiredMessages() {
		if len(msg.Content) > 0 {
			totalBytes += estimateContentBytes(msg.Content)
		}
		// Account for role + name overhead.
		totalBytes += len(msg.Role) + 4
	}
	// Add tool definitions overhead.
	if len(req.Tools) > 0 {
		toolBytes, _ := json.Marshal(req.Tools)
		totalBytes += len(toolBytes)
	}
	totalBytes += len(req.Extra["functions"])
	return totalBytes / 4
}

// Fixed per-block byte allotments for multimodal parts, expressed in
// the same 4-chars-per-token space as textual content so the caller's
// “/ 4“ step translates them into realistic token counts.
//   - image: ~258 tokens for a standard tile → 1032 char-equivalents
//   - audio: ~1500 tokens for up to ~45s (most eval clips) → 6000
//   - pdf  : ~2000 tokens / page, assume 1 page baseline → 8000
//
// These are intentionally generous so the gateway only blocks truly
// pathological payloads. The upstream provider runs the real tokenizer.
const (
	_multimodalImageBudget = 1032
	_multimodalAudioBudget = 6000
	_multimodalFileBudget  = 8000
)

// estimateContentBytes returns a character-count estimate of a single
// message's “content“ field that is safe for multimodal blocks.
func estimateContentBytes(content json.RawMessage) int {
	// Fast path: a plain JSON string → count its characters directly.
	trimmed := bytes.TrimSpace(content)
	if len(trimmed) == 0 {
		return 0
	}
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err == nil {
			return len(s)
		}
		return len(trimmed)
	}
	if trimmed[0] != '[' {
		// Unknown shape — fall back to raw length (matches prior behaviour).
		return len(trimmed)
	}
	// Structured multimodal array.
	var parts []struct {
		Type       string          `json:"type"`
		Text       string          `json:"text"`
		ImageURL   json.RawMessage `json:"image_url"`
		InputAudio json.RawMessage `json:"input_audio"`
		File       json.RawMessage `json:"file"`
	}
	if err := json.Unmarshal(trimmed, &parts); err != nil {
		return len(trimmed)
	}
	total := 0
	for _, p := range parts {
		switch p.Type {
		case "text":
			total += len(p.Text)
		case "image_url":
			total += _multimodalImageBudget
		case "input_audio":
			total += _multimodalAudioBudget
		case "file":
			total += _multimodalFileBudget
		default:
			// Unknown block type — be conservative and count ~1 token
			// so we still notice obvious bloat.
			total += 64
		}
	}
	return total
}
