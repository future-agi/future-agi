package routing

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"log/slog"
	"math/rand"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// MirrorProvider is the interface needed by the mirror to call a target provider.
type MirrorProvider interface {
	ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)
}

// MirrorProviderLookup resolves a provider by ID for mirroring.
type MirrorProviderLookup func(providerID string) (MirrorProvider, bool)

// MirrorRule is a resolved mirroring rule.
type MirrorRule struct {
	SourceModel    string
	TargetProvider string
	TargetModel    string
	SampleRate     float64
	ExperimentID   string
}

// ProductionInfo carries production-side data needed to build a ShadowResult.
// Passed to ExecuteAsync so the goroutine can build the complete comparison.
type ProductionInfo struct {
	RequestID  string
	AuthKeyID  string
	OrgID      string
	KeyOrgID   string
	Model      string
	Response   string // first 2000 chars of response text
	LatencyMs  int64
	Tokens     int // total tokens
	StatusCode int
}

// defaultMirrorConcurrency bounds in-flight mirror goroutines when the config
// leaves MaxConcurrent unset.
const defaultMirrorConcurrency = 64

// MirrorSlots counts in-flight mirror requests. A config reload builds a new
// Mirror while the old one's requests are still running, so the gateway shares
// one MirrorSlots across every Mirror it builds; each Mirror admits a request
// only while the shared count is below its own limit.
type MirrorSlots struct {
	inFlight atomic.Int64
}

func (s *MirrorSlots) tryAcquire(limit int64) bool {
	for {
		n := s.inFlight.Load()
		if n >= limit {
			return false
		}
		if s.inFlight.CompareAndSwap(n, n+1) {
			return true
		}
	}
}

func (s *MirrorSlots) release() { s.inFlight.Add(-1) }

// Mirror manages traffic mirroring for shadow testing.
type Mirror struct {
	rules  []MirrorRule
	lookup MirrorProviderLookup
	Store  *ShadowStore // nil when capture is disabled
	// slots and limit bound concurrent in-flight mirror goroutines. Shadow
	// traffic is best-effort, so at the limit a mirror is dropped rather than
	// queued, preventing unbounded goroutine/connection growth under load.
	slots *MirrorSlots
	limit int64
}

// NewMirror creates a mirror from config rules.
func NewMirror(cfg config.MirrorConfig, lookup MirrorProviderLookup) *Mirror {
	if !cfg.Enabled || len(cfg.Rules) == 0 {
		return nil
	}

	rules := make([]MirrorRule, len(cfg.Rules))
	for i, r := range cfg.Rules {
		rate := r.SampleRate
		if rate <= 0 {
			rate = 0
		}
		if rate > 1 {
			rate = 1
		}
		rules[i] = MirrorRule{
			SourceModel:    r.SourceModel,
			TargetProvider: r.TargetProvider,
			TargetModel:    r.TargetModel,
			SampleRate:     rate,
			ExperimentID:   r.ExperimentID,
		}
	}

	maxConcurrent := cfg.MaxConcurrent
	if maxConcurrent <= 0 {
		maxConcurrent = defaultMirrorConcurrency
	}

	return &Mirror{
		rules:  rules,
		lookup: lookup,
		slots:  &MirrorSlots{},
		limit:  int64(maxConcurrent),
	}
}

// ShareSlots makes m count its in-flight requests in s, together with every
// other Mirror sharing s. Call it before m handles any request.
func (m *Mirror) ShareSlots(s *MirrorSlots) {
	if m != nil && s != nil {
		m.slots = s
	}
}

// Limit returns m's concurrency bound, or defaultMirrorConcurrency when m is nil.
func (m *Mirror) Limit() int {
	if m == nil || m.limit <= 0 {
		return defaultMirrorConcurrency
	}
	return int(m.limit)
}

// MatchRule returns the first rule matching model without applying sample_rate.
func (m *Mirror) MatchRule(model string) (*MirrorRule, bool) {
	if m == nil {
		return nil, false
	}
	for i := range m.rules {
		r := &m.rules[i]
		if r.SourceModel == "*" || r.SourceModel == model {
			return r, true
		}
	}
	return nil, false
}

// ShouldMirror checks if a request for the given model should be mirrored.
// Returns the matching rule and true if mirroring should occur.
func (m *Mirror) ShouldMirror(model string) (*MirrorRule, bool) {
	if m == nil {
		return nil, false
	}

	for i := range m.rules {
		r := &m.rules[i]
		// Match model: exact or wildcard "*".
		if r.SourceModel != "*" && r.SourceModel != model {
			continue
		}
		// Sample rate check.
		if r.SampleRate <= 0 {
			continue
		}
		if r.SampleRate < 1.0 && rand.Float64() >= r.SampleRate {
			continue
		}
		return r, true
	}
	return nil, false
}

// MirrorTargetCheck reports whether a mirrored request may go to provider and
// model. It is called before the target provider is looked up.
type MirrorTargetCheck func(provider, model string) bool

const mirrorSkipTargetNotAllowed = "target_not_allowed_for_key"

// ExecuteAsync sends a mirrored request to the target provider asynchronously.
func (m *Mirror) ExecuteAsync(req *models.ChatCompletionRequest, sourceProvider, sourceModel string, prod *ProductionInfo) {
	m.ExecuteAsyncChecked(req, sourceProvider, sourceModel, prod, nil)
}

// ExecuteAsyncChecked is ExecuteAsync with a check on the matching rule's target.
func (m *Mirror) ExecuteAsyncChecked(req *models.ChatCompletionRequest, sourceProvider, sourceModel string, prod *ProductionInfo, allow MirrorTargetCheck) {
	m.ExecuteAsyncCheckedWithSecrets(req, sourceProvider, sourceModel, prod, allow)
}

// ExecuteAsyncCheckedWithSecrets is ExecuteAsyncChecked with request-scoped
// secrets that are redacted from mirror failure logs and shadow error records.
func (m *Mirror) ExecuteAsyncCheckedWithSecrets(req *models.ChatCompletionRequest, sourceProvider, sourceModel string, prod *ProductionInfo, allow MirrorTargetCheck, secrets ...string) {
	if m == nil || req == nil {
		return
	}

	rule, ok := m.ShouldMirror(req.Model)
	if !ok {
		return
	}

	targetModel := sourceModel
	if targetModel == "" {
		targetModel = req.Model
	}
	if rule.TargetModel != "" {
		targetModel = rule.TargetModel
	}
	if allow != nil && !allow(rule.TargetProvider, targetModel) {
		slog.Debug("mirror skipped",
			"reason", mirrorSkipTargetNotAllowed,
			"target_provider", rule.TargetProvider,
			"target_model", targetModel,
		)
		return
	}
	m.ExecuteRuleAsyncWithSecrets(rule, req, sourceProvider, sourceModel, prod, secrets...)
}

// ExecuteRuleAsync sends req to rule's target provider asynchronously, as
// ExecuteAsync does once ShouldMirror has picked rule.
func (m *Mirror) ExecuteRuleAsync(rule *MirrorRule, req *models.ChatCompletionRequest, sourceProvider, sourceModel string, prod *ProductionInfo) {
	m.ExecuteRuleAsyncWithSecrets(rule, req, sourceProvider, sourceModel, prod)
}

// ExecuteRuleAsyncWithSecrets sends req to rule's target provider
// asynchronously while redacting request-scoped secrets from failure logs and
// shadow error records.
func (m *Mirror) ExecuteRuleAsyncWithSecrets(rule *MirrorRule, req *models.ChatCompletionRequest, sourceProvider, sourceModel string, prod *ProductionInfo, secrets ...string) {
	if m == nil || rule == nil || req == nil {
		return
	}

	// Look up the target provider.
	provider, found := m.lookup(rule.TargetProvider)
	if !found {
		slog.Warn("mirror target provider not found",
			"target_provider", rule.TargetProvider,
			"source_model", sourceModel,
		)
		return
	}

	// Copy the request to avoid mutation.
	mirrorReq := *req
	if rule.TargetModel != "" {
		mirrorReq.Model = rule.TargetModel
	}
	mirrorReq.Stream = false // Never stream mirrors.

	// Capture references for the goroutine closure.
	store := m.Store
	experimentID := rule.ExperimentID
	promptHash := hashPrompt(req)
	logSecrets := append([]string(nil), secrets...)

	// Bound concurrent mirror goroutines. At the in-flight budget, drop this
	// shadow request rather than spawning an unbounded number of goroutines
	// (and upstream connections) under load.
	slots := m.slots
	if slots != nil {
		if !slots.tryAcquire(m.limit) {
			slog.Debug("mirror dropped: concurrency limit reached",
				"target_provider", rule.TargetProvider,
				"source_model", sourceModel,
			)
			return
		}
	}

	go func() {
		if slots != nil {
			defer slots.release()
		}
		defer func() {
			if r := recover(); r != nil {
				slog.Error("mirror goroutine panicked",
					"panic", r,
					"target_provider", rule.TargetProvider,
					"target_model", mirrorReq.Model,
				)
			}
		}()

		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()

		start := time.Now()
		resp, err := provider.ChatCompletion(ctx, models.WithoutAddedParts(&mirrorReq)) // it has no second call
		elapsed := time.Since(start)

		if err != nil {
			// The error is logged and posted with the shadow results, so it
			// carries no credential the upstream quoted back.
			safeErr := models.RedactSecrets(err.Error(), logSecrets...)
			slog.Debug("mirror request failed",
				"target_provider", rule.TargetProvider,
				"target_model", mirrorReq.Model,
				"source_provider", sourceProvider,
				"source_model", sourceModel,
				"error", safeErr,
				"elapsed_ms", elapsed.Milliseconds(),
			)

			// Store the failed shadow result if capture is enabled.
			if store != nil && prod != nil {
				store.Add(ShadowResult{
					RequestID:       prod.RequestID,
					ExperimentID:    experimentID,
					AuthKeyID:       prod.AuthKeyID,
					OrgID:           prod.OrgID,
					KeyOrgID:        prod.KeyOrgID,
					SourceModel:     sourceModel,
					ShadowModel:     mirrorReq.Model,
					SourceResponse:  prod.Response,
					ShadowResponse:  "",
					SourceLatencyMs: prod.LatencyMs,
					ShadowLatencyMs: elapsed.Milliseconds(),
					SourceTokens:    prod.Tokens,
					ShadowTokens:    0,
					SourceStatus:    prod.StatusCode,
					ShadowStatus:    0,
					ShadowError:     safeErr,
					PromptHash:      promptHash,
					CreatedAt:       time.Now(),
				})
			}
		} else {
			slog.Debug("mirror request completed",
				"target_provider", rule.TargetProvider,
				"target_model", mirrorReq.Model,
				"source_provider", sourceProvider,
				"source_model", sourceModel,
				"elapsed_ms", elapsed.Milliseconds(),
			)

			// Store the successful shadow result if capture is enabled.
			if store != nil && prod != nil {
				shadowTokens := 0
				if resp != nil && resp.Usage != nil {
					shadowTokens = resp.Usage.TotalTokens
				}

				store.Add(ShadowResult{
					RequestID:       prod.RequestID,
					ExperimentID:    experimentID,
					AuthKeyID:       prod.AuthKeyID,
					OrgID:           prod.OrgID,
					KeyOrgID:        prod.KeyOrgID,
					SourceModel:     sourceModel,
					ShadowModel:     mirrorReq.Model,
					SourceResponse:  prod.Response,
					ShadowResponse:  ExtractResponseText(resp),
					SourceLatencyMs: prod.LatencyMs,
					ShadowLatencyMs: elapsed.Milliseconds(),
					SourceTokens:    prod.Tokens,
					ShadowTokens:    shadowTokens,
					SourceStatus:    prod.StatusCode,
					ShadowStatus:    200,
					PromptHash:      promptHash,
					CreatedAt:       time.Now(),
				})
			}
		}
	}()
}

// ExtractResponseText extracts the text content from a chat completion response.
// Content is json.RawMessage — could be a JSON string or an array of content parts.
// Truncates to 2000 characters.
func ExtractResponseText(resp *models.ChatCompletionResponse) string {
	if resp == nil || len(resp.Choices) == 0 {
		return ""
	}
	raw := resp.Choices[0].Message.Content
	if len(raw) == 0 {
		return ""
	}

	// Try to unmarshal as a plain string first (most common case).
	var text string
	if err := json.Unmarshal(raw, &text); err == nil {
		if len(text) > 2000 {
			text = text[:2000]
		}
		return text
	}

	// Fallback: return the raw JSON (truncated).
	s := string(raw)
	if len(s) > 2000 {
		s = s[:2000]
	}
	return s
}

// hashPrompt creates a short hash of the prompt messages for dedup/matching.
func hashPrompt(req *models.ChatCompletionRequest) string {
	if req == nil || len(req.Messages) == 0 {
		return ""
	}
	data, err := json.Marshal(req.Messages)
	if err != nil {
		return ""
	}
	h := sha256.Sum256(data)
	return fmt.Sprintf("%x", h[:8])
}
