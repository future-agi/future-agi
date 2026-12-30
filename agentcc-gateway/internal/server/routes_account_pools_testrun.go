package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// Bounds of a Connected Account health-probe test run. The route is strictly a
// fixed tiny server-side health probe (never an arbitrary completion proxy).
const (
	poolTestMaxBodyBytes       = 4 << 10 // 4 KiB
	poolTestMaxPromptChars     = 64
	poolTestDefaultMaxToken    = 16
	poolTestMaxTokensCap       = 16
	poolTestDeadline           = 15 * time.Second
	poolTestProbeSystem        = "Health probe. Reply with ok."
	poolTestProbePrompt        = "Reply with ok."
	poolTestRateWindow         = time.Minute
	poolTestUserLimitPerWindow = 10
	poolTestOrgLimitPerWindow  = 30
	poolTestLimiterMaxBuckets  = 4096
)

// poolTestRateLimiter enforces bounded sliding-window per-user and per-org rate
// limits on POST /v1/account-pools/test.
type poolTestRateLimiter struct {
	mu      sync.Mutex
	window  time.Duration
	userMax int
	orgMax  int
	buckets map[string][]time.Time
	now     func() time.Time
}

func newPoolTestRateLimiter() *poolTestRateLimiter {
	return &poolTestRateLimiter{
		window:  poolTestRateWindow,
		userMax: poolTestUserLimitPerWindow,
		orgMax:  poolTestOrgLimitPerWindow,
		buckets: make(map[string][]time.Time),
		now:     time.Now,
	}
}

func (l *poolTestRateLimiter) allow(workspaceID, userID string) (bool, int) {
	if l == nil {
		return true, 0
	}
	now := l.now()
	cutoff := now.Add(-l.window)
	orgKey := "org:" + workspaceID
	userKey := "usr:" + workspaceID + ":" + userID

	l.mu.Lock()
	defer l.mu.Unlock()

	if len(l.buckets) > poolTestLimiterMaxBuckets {
		for k, ts := range l.buckets {
			pruned := pruneTimestamps(ts, cutoff)
			if len(pruned) == 0 {
				delete(l.buckets, k)
			} else {
				l.buckets[k] = pruned
			}
		}
	}

	orgHits := pruneTimestamps(l.buckets[orgKey], cutoff)
	userHits := pruneTimestamps(l.buckets[userKey], cutoff)

	if l.orgMax > 0 && len(orgHits) >= l.orgMax {
		l.buckets[orgKey] = orgHits
		l.buckets[userKey] = userHits
		return false, retryAfterSeconds(orgHits[0], l.window, now)
	}
	if l.userMax > 0 && len(userHits) >= l.userMax {
		l.buckets[orgKey] = orgHits
		l.buckets[userKey] = userHits
		return false, retryAfterSeconds(userHits[0], l.window, now)
	}

	l.buckets[orgKey] = append(orgHits, now)
	l.buckets[userKey] = append(userHits, now)
	return true, 0
}

func pruneTimestamps(ts []time.Time, cutoff time.Time) []time.Time {
	if len(ts) == 0 {
		return nil
	}
	i := 0
	for i < len(ts) && !ts[i].After(cutoff) {
		i++
	}
	if i == 0 {
		return ts
	}
	if i >= len(ts) {
		return nil
	}
	out := make([]time.Time, len(ts)-i)
	copy(out, ts[i:])
	return out
}

func retryAfterSeconds(oldest time.Time, window time.Duration, now time.Time) int {
	rem := oldest.Add(window).Sub(now)
	sec := int(rem.Seconds()) + 1
	if sec < 1 {
		sec = 1
	}
	return sec
}

// errPoolProviderBuild marks a failure to set up the provider client for a
// pooled account (no credential, unsupported provider, refused base URL), as
// distinct from the provider failing to answer.
var errPoolProviderBuild = errors.New("connected account provider could not be set up")

type accountPoolTestRequest struct {
	Model     string `json:"model"`
	Provider  string `json:"provider,omitempty"`
	AccountID string `json:"account_id,omitempty"`
	Prompt    string `json:"prompt"`
	System    string `json:"system,omitempty"`
	MaxTokens int    `json:"max_tokens,omitempty"`
}

type accountPoolTestAccount struct {
	ID             string `json:"id"`
	Label          string `json:"label"`
	Provider       string `json:"provider"`
	Scope          string `json:"scope"`
	AuthType       string `json:"auth_type"`
	KeyFingerprint string `json:"key_fingerprint"`
}

type accountPoolTestUsage struct {
	PromptTokens     int `json:"prompt_tokens"`
	CompletionTokens int `json:"completion_tokens"`
	TotalTokens      int `json:"total_tokens"`
	CacheReadTokens  int `json:"cache_read_tokens"`
	CacheWriteTokens int `json:"cache_write_tokens"`
}

// handleAccountPoolTest handles POST /v1/account-pools/test: one real,
// non-streaming chat completion sent through the caller's Connected Accounts
// with the workspace balancing policy (cache-sticky balanced by default) and
// 429 failover. It answers which account served it, without any secret.
//
// It sits under /v1/ so KeyAuth enforces authentication, and it fails closed
// with 401 on its own when no verified caller resolves (GAP-05).
func (s *Server) handleAccountPoolTest(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if s.accountPoolMgr == nil || s.handlers == nil || s.handlers.orgProviderCache == nil {
		writePoolTestError(w, http.StatusServiceUnavailable, "pool_unavailable", "Connected Accounts are not available on this gateway", nil)
		return
	}
	caller, err := s.resolveAccountPoolCaller(r)
	if err != nil || !caller.Valid() {
		writePoolTestError(w, http.StatusUnauthorized, "unauthorized", "A valid authenticated workspace credential is required", nil)
		return
	}

	if s.accountPoolTestLimiter == nil {
		s.accountPoolTestLimiter = newPoolTestRateLimiter()
	}
	if allowed, retryAfter := s.accountPoolTestLimiter.allow(caller.WorkspaceID, caller.UserID); !allowed {
		w.Header().Set("Retry-After", strconv.Itoa(retryAfter))
		writePoolTestError(w, http.StatusTooManyRequests, "rate_limit_exceeded",
			"Too many account pool health probes. Please retry shortly.", map[string]any{
				"retry_after_seconds": retryAfter,
			})
		return
	}

	var req accountPoolTestRequest
	body, err := io.ReadAll(io.LimitReader(r.Body, poolTestMaxBodyBytes+1))
	if err != nil || len(body) > poolTestMaxBodyBytes || json.Unmarshal(body, &req) != nil {
		writePoolTestError(w, http.StatusBadRequest, "invalid_request", "Send a JSON body with model", nil)
		return
	}
	req.Model = strings.TrimSpace(req.Model)
	req.Provider = strings.ToLower(strings.TrimSpace(req.Provider))
	req.Prompt = strings.TrimSpace(req.Prompt)
	req.System = strings.TrimSpace(req.System)
	if req.Model == "" {
		writePoolTestError(w, http.StatusBadRequest, "invalid_request", "model is required", nil)
		return
	}
	if len(req.Prompt) > poolTestMaxPromptChars || len(req.System) > poolTestMaxPromptChars {
		writePoolTestError(w, http.StatusBadRequest, "invalid_request",
			fmt.Sprintf("arbitrary prompts are not permitted on health probe (prompt and system must each be at most %d characters)", poolTestMaxPromptChars), nil)
		return
	}
	if req.MaxTokens < 0 || req.MaxTokens > poolTestMaxTokensCap {
		writePoolTestError(w, http.StatusBadRequest, "invalid_request",
			fmt.Sprintf("max_tokens must be between 1 and %d for health probe", poolTestMaxTokensCap), nil)
		return
	}
	// Enforce the caller API key's model/provider ACL so restricted keys cannot
	// use /v1/account-pools/test to reach disallowed models or providers.
	if s.keyStore != nil {
		if id, ok := middleware.KeyIdentity(r.Context()); ok && id.KeyID != "" {
			if key := s.keyStore.Snapshot(s.keyStore.Get(id.KeyID)); key != nil {
				if !key.CanAccessModel(req.Model) {
					writePoolTestError(w, http.StatusForbidden, "forbidden", "API key is not permitted to access this model", nil)
					return
				}
				provToCheck := req.Provider
				if provToCheck == "" {
					if prefix, _, hasPrefix := strings.Cut(req.Model, "/"); hasPrefix {
						provToCheck = strings.ToLower(strings.TrimSpace(prefix))
					}
				}
				if provToCheck != "" && !key.CanAccessProvider(provToCheck) {
					writePoolTestError(w, http.StatusForbidden, "forbidden", "API key is not permitted to access this provider", nil)
					return
				}
			}
		}
	}

	maxTokens := req.MaxTokens
	if maxTokens <= 0 {
		maxTokens = poolTestDefaultMaxToken
	}
	if maxTokens > poolTestMaxTokensCap {
		maxTokens = poolTestMaxTokensCap
	}

	ctx, cancel := context.WithTimeout(r.Context(), poolTestDeadline)
	defer cancel()

	policy := s.accountPoolMgr.GetPolicy(caller.WorkspaceID)
	started := time.Now()
	var (
		resp      *models.ChatCompletionResponse
		upstream  string
		attempts  int
		lastError error
	)
	sel, res, execErr := s.accountPoolMgr.ExecuteWithFailover(ctx, caller, accountpool.SelectRequest{
		Provider:     req.Provider,
		Model:        req.Model,
		AccountID:    strings.TrimSpace(req.AccountID),
		SystemPrompt: poolTestProbeSystem,
	}, func(ctx context.Context, sel *accountpool.SelectedAccount) accountpool.AttemptResult {
		attempts++
		p, model, buildErr := s.poolTestProvider(caller.WorkspaceID, sel, req.Model)
		if buildErr != nil {
			lastError = buildErr
			return accountpool.AttemptResult{Err: buildErr}
		}
		upstream = model
		// Always send the fixed tiny server-side health-probe prompt; never forward
		// arbitrary caller prompt/system text so /test cannot be abused as a proxy.
		chatReq := &models.ChatCompletionRequest{
			Model:     model,
			Messages:  poolTestMessages(poolTestProbeSystem, poolTestProbePrompt),
			MaxTokens: &maxTokens,
		}
		out, callErr := p.ChatCompletion(ctx, chatReq)
		if callErr != nil {
			lastError = callErr
			status := poolTestErrorStatus(callErr)
			if status == http.StatusUnauthorized {
				// As on ordinary traffic, an account whose own call is refused with
				// a 401 is not selected again until its owner reconnects it.
				s.accountPoolMgr.MarkReauthRequired(sel.Account.ID, true)
			}
			return accountpool.AttemptResult{StatusCode: status, Err: callErr}
		}
		resp = out
		result := accountpool.AttemptResult{StatusCode: http.StatusOK}
		if out != nil && out.Usage != nil {
			out.Usage.ParseDetails()
			result.CacheUsage = &accountpool.CacheUsage{
				PromptTokens:     int64(out.Usage.PromptTokens),
				CacheReadTokens:  int64(out.Usage.PromptDetails.CachedTokens),
				CacheWriteTokens: int64(out.Usage.PromptDetails.CacheWriteTokens),
				TotalTokens:      int64(out.Usage.TotalTokens),
			}
			result.TokensUsed = int64(out.Usage.TotalTokens)
		}
		return result
	})
	latency := time.Since(started).Milliseconds()

	var routed *accountPoolTestAccount
	if sel != nil && sel.Account != nil {
		routed = &accountPoolTestAccount{
			ID:             sel.Account.ID,
			Label:          sel.Account.Label,
			Provider:       sel.Account.Provider,
			Scope:          string(sel.Account.Scope),
			AuthType:       string(sel.Account.AuthType),
			KeyFingerprint: sel.Account.KeyFingerprint,
		}
	}

	routedID := ""
	if routed != nil {
		routedID = routed.ID
	}
	failed := execErr != nil || resp == nil
	// lastError is also set when another account then answered.
	var failure poolTestFailure
	if failed {
		failure = readPoolTestFailure(lastError, time.Now())
	}
	// With no error status of the provider, the log and the answer both give
	// the status that the tracker got.
	upstreamStatus := failure.status
	if upstreamStatus == 0 {
		upstreamStatus = res.StatusCode
	}
	fields := []any{
		"workspace_id", caller.WorkspaceID,
		"user_id", caller.UserID,
		"model", req.Model,
		"routed_account_id", routedID,
		"latency_ms", latency,
		"attempts", attempts,
		"ok", !failed,
	}
	if failed {
		fields = append(fields,
			"upstream_status", upstreamStatus,
			"provider_error_type", failure.errorType,
			"retry_after_seconds", failure.retryAfter,
		)
	}
	slog.Info("accountpool.test_probe", fields...)

	if failed {
		switch {
		case errors.Is(execErr, accountpool.ErrUnauthenticated):
			writePoolTestError(w, http.StatusUnauthorized, "unauthorized", "Authentication required", nil)
		case errors.Is(execErr, accountpool.ErrNoEligibleAccount):
			writePoolTestError(w, http.StatusConflict, "no_eligible_account",
				"No connected account can serve this model right now. It may be paused, cooling down after a 429, at its cap, or not offer this model.", nil)
		case errors.Is(execErr, context.DeadlineExceeded) || errors.Is(ctx.Err(), context.DeadlineExceeded):
			writePoolTestError(w, http.StatusGatewayTimeout, "timeout", "The provider did not answer within 15 seconds", map[string]any{
				"routed_account": routed, "latency_ms": latency,
			})
		case errors.Is(lastError, errPoolProviderBuild):
			writePoolTestError(w, http.StatusBadGateway, "provider_setup_failed",
				"The gateway couldn't set up this provider for the connected account. Check the account's provider and credential.", map[string]any{
					"routed_account": routed, "latency_ms": latency,
				})
		default:
			extra := map[string]any{
				"routed_account":  routed,
				"latency_ms":      latency,
				"upstream_status": upstreamStatus,
				"attempts":        attempts,
			}
			if failure.status == 0 {
				// Preserve the same safe provider/quota metadata on transport or
				// unclassified upstream failures as on typed provider errors.
				providerErrorType := failure.errorType
				if providerErrorType == "" {
					var apiErr *models.APIError
					if errors.As(lastError, &apiErr) && apiErr != nil && poolTestErrorTypes[apiErr.Type] && !apiErr.SyntheticType {
						providerErrorType = apiErr.Type
					}
				}
				if providerErrorType == "" && sel != nil && sel.Account != nil && strings.EqualFold(sel.Account.OAuthProvider, "openai-codex") {
					providerErrorType = "provider_error"
				}
				extra["provider_error_type"] = providerErrorType
				if sel != nil && sel.Account != nil {
					extra["quota"] = s.accountPoolMgr.Quota().Snapshot(sel.Account)
				}
				writePoolTestError(w, http.StatusBadGateway, "upstream_error", poolTestNoAnswerMessage(upstreamStatus), extra)
				return
			}
			// When the tracker rests the account or the model after this failure, a test before
			// the rest ends is refused here, whatever time the provider gave.
			providerGaveTime := failure.retryAfter > 0
			if sel != nil && sel.Account != nil {
				if wait := time.Until(s.accountPoolMgr.Quota().RestUntil(sel.Account.ID, sel.ModelKey)); wait > 0 {
					failure.retryAfter = max(failure.retryAfter, wholeSeconds(wait))
				}
			}
			providerErrorType := failure.errorType
			if providerErrorType == "" {
				var apiErr *models.APIError
				if errors.As(lastError, &apiErr) && apiErr != nil && poolTestErrorTypes[apiErr.Type] && !apiErr.SyntheticType {
					providerErrorType = apiErr.Type
				}
			}
			if providerErrorType == "" && sel != nil && sel.Account != nil && strings.EqualFold(sel.Account.OAuthProvider, "openai-codex") {
				providerErrorType = "provider_error"
			}
			extra["provider_error_type"] = providerErrorType
			if failure.retryAfter > 0 {
				extra["retry_after_seconds"] = failure.retryAfter
			}
			if sel != nil && sel.Account != nil {
				extra["quota"] = s.accountPoolMgr.Quota().Snapshot(sel.Account)
			}
			writePoolTestError(w, http.StatusBadGateway, "upstream_error", failure.message(attempts, providerGaveTime), extra)
		}
		return
	}

	reply := ""
	finish := ""
	if len(resp.Choices) > 0 {
		reply = poolTestMessageText(resp.Choices[0].Message.Content)
		finish = resp.Choices[0].FinishReason
	}
	usage := accountPoolTestUsage{}
	if resp.Usage != nil {
		usage = accountPoolTestUsage{
			PromptTokens:     resp.Usage.PromptTokens,
			CompletionTokens: resp.Usage.CompletionTokens,
			TotalTokens:      resp.Usage.TotalTokens,
			CacheReadTokens:  resp.Usage.PromptDetails.CachedTokens,
			CacheWriteTokens: resp.Usage.PromptDetails.CacheWriteTokens,
		}
	}
	model := resp.Model
	if model == "" {
		model = upstream
	}
	strategy := string(policy.Strategy)
	if strategy == "" {
		strategy = string(accountpool.StrategyCacheStickyBalanced)
	}
	writePoolTestJSON(w, http.StatusOK, map[string]any{
		"status":             "ok",
		"requested_model":    req.Model,
		"model":              model,
		"reply":              reply,
		"finish_reason":      finish,
		"routed_account":     routed,
		"latency_ms":         latency,
		"usage":              usage,
		"cache_read_tokens":  usage.CacheReadTokens,
		"sticky_account_hit": sel.StickyAccountHit,
		"strategy":           strategy,
		"attempts":           attempts,
	})
}

// poolTestProvider builds (or reuses) the provider client for the selected
// pooled account, keyed per account so credentials never mix across accounts.
func (s *Server) poolTestProvider(workspaceID string, sel *accountpool.SelectedAccount, model string) (providers.Provider, string, error) {
	if sel == nil || sel.Account == nil {
		return nil, "", accountpool.ErrNoEligibleAccount
	}
	secret := sel.Credentials.ActiveSecret()
	if secret == "" {
		return nil, "", errPoolProviderBuild
	}
	allowCfgBase := s.handlers != nil && s.handlers.allowConfigBaseURLForOAuth
	p, err := buildAccountPoolProviderWithOptions(s.handlers.orgProviderCache, s.copilotPoolCache, workspaceID, sel, secret, allowCfgBase)
	if err != nil || p == nil {
		return nil, "", errPoolProviderBuild
	}
	upstream := model
	if prefix, suffix, ok := strings.Cut(model, "/"); ok && strings.EqualFold(prefix, sel.Account.Provider) {
		upstream = suffix
	}
	return p, upstream, nil
}

func poolTestMessages(system, prompt string) []models.Message {
	text := func(v string) json.RawMessage {
		raw, _ := json.Marshal(v)
		return raw
	}
	msgs := make([]models.Message, 0, 2)
	if strings.TrimSpace(system) != "" {
		msgs = append(msgs, models.Message{Role: "system", Content: text(system)})
	}
	return append(msgs, models.Message{Role: "user", Content: text(prompt)})
}

// poolTestMessageText reads an assistant message's text from either a JSON
// string or an array of content parts.
func poolTestMessageText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if json.Unmarshal(raw, &parts) == nil {
		var b strings.Builder
		for _, part := range parts {
			b.WriteString(part.Text)
		}
		return b.String()
	}
	return ""
}

// poolTestErrorStatus is the status the quota tracker and the failover see.
func poolTestErrorStatus(err error) int {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) && apiErr != nil {
		if apiErr.UpstreamStatus > 0 {
			return apiErr.UpstreamStatus
		}
		return apiErr.Status
	}
	return 0
}

// poolTestFailure is what a test run may tell about a provider's error answer.
// It never holds the provider's own text, which can quote key fragments.
type poolTestFailure struct {
	status     int    // the provider's own HTTP error status, 0 when it gave none
	errorType  string // one of poolTestErrorTypes, or ""
	retryAfter int    // seconds from the provider's Retry-After, or 0
}

// poolTestErrorTypes are the error types and codes that Anthropic, OpenAI and
// Google document. Any other value is left out: a provider can put anything in
// these fields. The Codex and Copilot adapters keep no type of the provider.
var poolTestErrorTypes = map[string]bool{
	// Anthropic; OpenAI shares some of them.
	"api_error":             true,
	"authentication_error":  true,
	"billing_error":         true,
	"conflict_error":        true,
	"invalid_request_error": true,
	"not_found_error":       true,
	"overloaded_error":      true,
	"permission_error":      true,
	"rate_limit_error":      true,
	"request_too_large":     true,
	"timeout_error":         true,
	// OpenAI.
	"insufficient_quota":        true,
	"invalid_api_key":           true,
	"model_not_found":           true,
	"rate_limit_exceeded":       true,
	"server_error":              true,
	"service_unavailable_error": true,
	"slow_down":                 true,
	// Google.
	"DEADLINE_EXCEEDED":   true,
	"FAILED_PRECONDITION": true,
	"INTERNAL":            true,
	"INVALID_ARGUMENT":    true,
	"NOT_FOUND":           true,
	"PERMISSION_DENIED":   true,
	"RESOURCE_EXHAUSTED":  true,
	"UNAUTHENTICATED":     true,
	"UNAVAILABLE":         true,
}

// poolTestMaxRetryAfter is the longest retry time taken from a provider: a
// monthly quota can end after 31 days. A longer one is no real answer, and near
// the integer limits it overflows.
const poolTestMaxRetryAfter = 31 * 24 * time.Hour

func readPoolTestFailure(err error, now time.Time) poolTestFailure {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr == nil {
		return poolTestFailure{}
	}
	f := poolTestFailure{status: apiErr.ProviderStatus}
	if f.status == 0 {
		f.status = apiErr.UpstreamStatus
	}
	if f.status < http.StatusBadRequest {
		// The provider did not refuse: its answer could not be read.
		return poolTestFailure{}
	}
	// Only an error parsed from the provider's answer carries its type. The
	// Anthropic and Gemini adapters keep it in Code, as "provider_<type>".
	if apiErr.ProviderStatus > 0 {
		if code := strings.TrimPrefix(apiErr.Code, "provider_"); poolTestErrorTypes[code] && !apiErr.SynthesizedCode {
			f.errorType = code
		} else if poolTestErrorTypes[apiErr.Type] && !apiErr.SynthesizedType {
			f.errorType = apiErr.Type
		}
	}
	raw := sanitizeRetryAfter(apiErr.RetryAfter)
	if sec, err := strconv.Atoi(raw); err == nil && sec <= int(poolTestMaxRetryAfter/time.Second) {
		f.retryAfter = sec
	} else if at, err := http.ParseTime(raw); err == nil && at.Sub(now) <= poolTestMaxRetryAfter {
		f.retryAfter = wholeSeconds(at.Sub(now))
	}
	return f
}

// wholeSeconds rounds d up to seconds; 0 when d is not positive.
func wholeSeconds(d time.Duration) int {
	if d <= 0 {
		return 0
	}
	return int((d + time.Second - 1) / time.Second)
}

// message says what the provider answered, and no cause that it did not give.
// With several accounts, the answer and the time are those of the last one. The
// account's own rest is never presented as a time at which the provider accepts.
func (f poolTestFailure) message(attempts int, providerGaveTime bool) string {
	msg := fmt.Sprintf("The provider answered %d", f.status)
	if f.errorType != "" {
		msg += " (" + f.errorType + ")"
	}
	if attempts > 1 {
		msg += fmt.Sprintf(" for the last of the %d connected accounts tried", attempts)
	}
	msg += "."
	switch {
	case f.status == http.StatusUnauthorized:
		msg += " It rejected this connected account's credentials. Reconnect the account and try again."
	case f.status == http.StatusNotFound && (f.errorType == "not_found_error" || f.errorType == "model_not_found" || f.errorType == "NOT_FOUND"):
		msg += " This model is not available on the connected account."
	case f.retryAfter == 0:
	case attempts > 1:
		msg += " This account can be tested again in " + waitText(f.retryAfter) + "."
	case providerGaveTime:
		msg += " Try again in " + waitText(f.retryAfter) + "."
	default:
		msg += " The next test of this account can run in " + waitText(f.retryAfter) + "."
	}
	return msg
}

// waitText is seconds in the unit a person reads, rounded up.
func waitText(seconds int) string {
	switch {
	case seconds == 1:
		return "1 second"
	case seconds < 120:
		return fmt.Sprintf("%d seconds", seconds)
	case seconds < 2*60*60:
		return fmt.Sprintf("%d minutes", (seconds-1)/60+1)
	default:
		return fmt.Sprintf("%d hours", (seconds-1)/3600+1)
	}
}

// poolTestNoAnswerMessage is for a failure with no error status of the provider.
func poolTestNoAnswerMessage(status int) string {
	if status > 0 && status < http.StatusBadRequest {
		return "The gateway could not read the provider's answer."
	}
	if status > 0 {
		return fmt.Sprintf("The provider returned an error (HTTP %d).", status)
	}
	return "The provider could not be reached from the gateway."
}

func writePoolTestError(w http.ResponseWriter, status int, code, message string, extra map[string]any) {
	payload := map[string]any{
		"status": "error",
		"error": map[string]any{
			"code":    code,
			"message": message,
			"type":    "account_pool_error",
		},
	}
	for k, v := range extra {
		payload[k] = v
	}
	writePoolTestJSON(w, status, payload)
}

func writePoolTestJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}
