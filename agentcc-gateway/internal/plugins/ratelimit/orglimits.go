package ratelimit

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

// The org's rate_limiting section reaches this plugin as metadata the handler
// stamps from the org config (applyOrgRateLimitOverrides, contract K7). Each
// value is a decimal limit, except per_model_rpm: a JSON object of model ->
// requests per minute holding the request's model.
const (
	metaOrgRPM            = "org_rate_limit_rpm"
	metaOrgTPM            = "org_rate_limit_tpm"
	metaPerKeyRPM         = "org_rate_limit_per_key_rpm"
	metaPerKeyTPM         = "org_rate_limit_per_key_tpm"
	metaPerUserRPM        = "org_rate_limit_per_user_rpm"
	metaPerModelRPM       = "org_rate_limit_per_model_rpm"
	metaPerKeyMaxParallel = "org_rate_limit_per_key_max_parallel"

	// metaTPMHold carries a token reservation from ProcessRequest to
	// ProcessResponse. The ratelimit_ prefix is reserved: a caller's metadata
	// cannot set it.
	metaTPMHold = "ratelimit_tpm_hold"
	// metaParallelHold carries the in-flight slot of per_key_max_parallel
	// (lease id|local) to ProcessResponse, which gives it back. Reserved like
	// metaTPMHold.
	metaParallelHold = "ratelimit_parallel_hold"
)

// limitName is a limit as a refusal names it: the field that set it and what
// it counts.
type limitName struct{ field, what string }

var (
	limitKeyOwn         = limitName{"rate_limit_rpm", "this API key's own requests per minute"}
	limitPerKeyRPM      = limitName{"per_key_rpm", "requests per minute for each API key of this organization"}
	limitNodeRPM        = limitName{"rate_limiting.global_rpm", "requests per minute for each API key on this gateway"}
	limitOrgRPM         = limitName{"global_rpm", "this organization's requests per minute, all keys together"}
	limitOrgTPM         = limitName{"global_tpm", "this organization's tokens per minute, all keys together"}
	limitPerKeyTPM      = limitName{"per_key_tpm", "tokens per minute for each API key of this organization"}
	limitPerModel       = limitName{"per_model_rpm", "requests per minute for each model in this organization"}
	limitPerUser        = limitName{"per_user_rpm", "requests per minute for each user in this organization"}
	limitPerKeyParallel = limitName{"per_key_max_parallel", "in-flight requests for each API key of this organization"}
)

// hasOrgLimits reports whether the handler stamped any of the org's own
// limits (per_key_rpm is the per-key limit's, read in ProcessRequest). It
// only reads the map, so an org without limits pays no allocation.
func hasOrgLimits(rc *models.RequestContext) bool {
	return rc.Metadata[metaOrgRPM] != "" || rc.Metadata[metaOrgTPM] != "" ||
		rc.Metadata[metaPerKeyTPM] != "" || rc.Metadata[metaPerUserRPM] != "" ||
		rc.Metadata[metaPerModelRPM] != "" || rc.Metadata[metaPerKeyMaxParallel] != ""
}

// stampedLimit is the positive limit under key, or 0. A value the caller sent
// in its own metadata (CustomMetadataKeys) is never a limit: the reserved
// org_ prefix keeps it out today, and this keeps it out should that change.
func stampedLimit(rc *models.RequestContext, key string) int64 {
	v := rc.Metadata[key]
	if v == "" || callerSupplied(rc, key) {
		return 0
	}
	n, err := strconv.ParseInt(v, 10, 64)
	if err != nil || n <= 0 {
		return 0
	}
	return n
}

func callerSupplied(rc *models.RequestContext, key string) bool {
	return slices.Contains(rc.CustomMetadataKeys, key)
}

// requestOrgID is the org the handler resolved the request to.
func requestOrgID(rc *models.RequestContext) string {
	if org := rc.Metadata["org_id"]; org != "" {
		return org
	}
	return rc.Metadata["key_org_id"]
}

// requestUserID is contract K4's user id: the agent context's user id
// (x-agentcc-user-id or metadata.agent.user_id), else the body's user
// (rc.UserID), else none. When the request names no user the auth plugin
// fills rc.UserID with the key's owner, the user budgets fall back to; that
// is not a user this limit counts, unless the body itself names it.
func requestUserID(rc *models.RequestContext) string {
	if rc.Agent.UserID != "" {
		return rc.Agent.UserID
	}
	u := rc.UserID
	if u != "" && u == rc.Metadata["auth_key_owner"] && !bodyNamesUser(rc, u) {
		return ""
	}
	return u
}

// bodyNamesUser reports whether the request body's own user field is u.
func bodyNamesUser(rc *models.RequestContext, u string) bool {
	switch {
	case rc.Request != nil:
		return rc.Request.User == u
	case rc.EmbeddingRequest != nil:
		return rc.EmbeddingRequest.User == u
	}
	return false
}

// modelLimit is one per-model counter: the model counted and its requests
// per minute.
type modelLimit struct {
	model string
	rpm   int64
}

// stampedModelLimits is the per-model limits this request counts against.
// The first is the stamped object's entry for the request's model, or its
// only entry: the handler stamps the model before routing may rename it (a
// model_map alias), so the stamped name is the one counted. When a routing
// override sends the request to another model (rc.RoutedModel: a
// routing.targets or conditional route model_override), that model is
// counted too (OME-1057), under its own entry or else the same limit, since
// the org's per_model_rpm is one limit applied to each model. As with the
// per-model budget, which judges both names, the routed model's RPM cannot
// be bypassed through an alias, and the requested name's keeps counting.
func stampedModelLimits(rc *models.RequestContext) ([2]modelLimit, int) {
	var out [2]modelLimit
	v := rc.Metadata[metaPerModelRPM]
	if v == "" || callerSupplied(rc, metaPerModelRPM) {
		return out, 0
	}
	var m map[string]int64
	if json.Unmarshal([]byte(v), &m) != nil {
		return out, 0
	}
	var requested modelLimit
	if r := m[rc.Model]; r > 0 {
		requested = modelLimit{rc.Model, r}
	} else if len(m) == 1 {
		for model, r := range m {
			if r > 0 {
				requested = modelLimit{model, r}
			}
		}
	}
	n := 0
	if requested.rpm > 0 {
		out[n] = requested
		n++
	}
	if routed := rc.RoutedModel; routed != "" && routed != rc.Model && routed != requested.model {
		r := m[routed]
		if r <= 0 {
			r = requested.rpm
		}
		if r > 0 {
			out[n] = modelLimit{routed, r}
			n++
		}
	}
	return out, n
}

// keyPart is a value as a part of a counter key: as it is when it is at most
// 64 bytes and holds none of ':', '{', '}', else "#" and its SHA-256 (128
// bits, hex). A raw part never starts with '#', so the two never meet, and no
// part holds ':', so a key names one (org, kind, value) only.
func keyPart(s string) string {
	if s != "" && len(s) <= 64 && !strings.ContainsAny(s, ":{}") && s[0] != '#' {
		return s
	}
	sum := sha256.Sum256([]byte(s))
	return "#" + hex.EncodeToString(sum[:16])
}

func orgCounter(org, kind string) string {
	return "org:" + keyPart(org) + ":" + kind
}

func orgCounterFor(org, kind, value, unit string) string {
	return "org:" + keyPart(org) + ":" + kind + ":" + keyPart(value) + ":" + unit
}

// tokenScope is which token counters a reservation was added to.
const (
	scopeOrgTPM = 1 << iota
	scopeKeyTPM
)

// processOrg checks the request against the key's RPM (keyRPM, from source)
// and every org limit the handler stamped, together: the request is counted
// against all of them or, when one refuses, against none.
func (p *Plugin) processOrg(ctx context.Context, rc *models.RequestContext, orgID, keyID, realKeyID string, keyRPM int64, source limitName) pipeline.PluginResult {
	var checkBuf [7]redisstate.LimitCheck
	var nameBuf [7]limitName
	var tokensBuf [7]bool
	checks, names, tokens := checkBuf[:0], nameBuf[:0], tokensBuf[:0]
	add := func(key string, limit, cost int64, name limitName, isTokens bool) {
		checks = append(checks, redisstate.LimitCheck{Key: key, Limit: limit, Cost: cost})
		names = append(names, name)
		tokens = append(tokens, isTokens)
	}

	if keyRPM > 0 {
		add(keyID, keyRPM, 1, source, false) // the key's counter, as Allow keeps it
	}
	if n := stampedLimit(rc, metaOrgRPM); n > 0 {
		add(orgCounter(orgID, "rpm"), n, 1, limitOrgRPM, false)
	}
	// A request a routing override sends to another model counts under both
	// names, together: both must have room, and a refusal counts under
	// neither. The refusal names the field only, never the routed model.
	modelLimits, nModel := stampedModelLimits(rc)
	for _, ml := range modelLimits[:nModel] {
		add(orgCounterFor(orgID, "model", ml.model, "rpm"), ml.rpm, 1, limitPerModel, false)
	}
	if user := requestUserID(rc); user != "" {
		if n := stampedLimit(rc, metaPerUserRPM); n > 0 {
			add(orgCounterFor(orgID, "user", user, "rpm"), n, 1, limitPerUser, false)
		}
	}
	orgTPM := stampedLimit(rc, metaOrgTPM)
	var keyTPM int64
	if realKeyID != "" {
		keyTPM = stampedLimit(rc, metaPerKeyTPM)
	}
	var estimate int64
	scope := 0
	if orgTPM > 0 || keyTPM > 0 {
		estimate = estimateTokens(rc)
	}
	if orgTPM > 0 {
		add(orgCounter(orgID, "tpm"), orgTPM, estimate, limitOrgTPM, true)
		scope |= scopeOrgTPM
	}
	if keyTPM > 0 {
		add(orgCounterFor(orgID, "key", realKeyID, "tpm"), keyTPM, estimate, limitPerKeyTPM, true)
		scope |= scopeKeyTPM
	}
	// The key's in-flight slot is taken before any counter is added to, and
	// given back when a counter refuses: the request holds all or none.
	var leaseKey, leaseID string
	if realKeyID != "" {
		if n := stampedLimit(rc, metaPerKeyMaxParallel); n > 0 {
			leaseKey = orgCounterFor(orgID, "key", realKeyID, "parallel")
			leaseID = newLeaseID()
			ok, local := p.conc.Acquire(leaseKey, leaseID, n, leaseTTL(ctx))
			if !ok {
				return pipeline.ResultError(rateLimitExceeded(limitPerKeyParallel, n, 1))
			}
			rc.Metadata[metaParallelHold] = leaseID + "|" + localFlag(local)
		}
	}
	if len(checks) == 0 {
		return pipeline.ResultContinue() // only per_user_rpm and no user id, or only the slot
	}

	d := p.multi.AllowN(checks)
	if !d.Allowed {
		p.releaseParallel(rc)
		c := checks[d.Refused]
		return pipeline.ResultError(rateLimitExceeded(names[d.Refused], c.Limit, c.ResetSeconds))
	}

	// x-ratelimit-*-requests and -tokens report the tightest counter of each.
	req, tok := -1, -1
	for i := range checks {
		switch {
		case tokens[i] && (tok < 0 || checks[i].Remaining < checks[tok].Remaining):
			tok = i
		case !tokens[i] && (req < 0 || checks[i].Remaining < checks[req].Remaining):
			req = i
		}
	}
	if req >= 0 {
		rc.Metadata["ratelimit_limit"] = strconv.FormatInt(checks[req].Limit, 10)
		rc.Metadata["ratelimit_remaining"] = strconv.FormatInt(checks[req].Remaining, 10)
		rc.Metadata["ratelimit_reset"] = strconv.Itoa(checks[req].ResetSeconds)
	}
	if tok >= 0 {
		rc.SetResponseHeader("x-ratelimit-limit-tokens", strconv.FormatInt(checks[tok].Limit, 10))
		rc.SetResponseHeader("x-ratelimit-remaining-tokens", strconv.FormatInt(checks[tok].Remaining, 10))
		rc.SetResponseHeader("x-ratelimit-reset-tokens", strconv.Itoa(checks[tok].ResetSeconds))
		rc.Metadata[metaTPMHold] = tokenHold{
			estimate:  estimate,
			window:    d.Window,
			local:     d.Local,
			scope:     scope,
			remaining: checks[tok].Remaining,
		}.encode()
	}
	return pipeline.ResultContinue()
}

// estimateTokens is what a request is expected to use, held against its
// token limits while it runs: its messages at ~4 characters a token plus its
// max_completion_tokens or max_tokens, or its embedding input's length / 4.
// A request of another kind holds nothing and counts its usage when done.
func estimateTokens(rc *models.RequestContext) int64 {
	switch {
	case rc.Request != nil:
		n := int64(tokenizer.EstimateTokens(rc.Request.Messages))
		if m := rc.Request.MaxCompletionTokens; m != nil && *m > 0 {
			n += int64(*m)
		} else if m := rc.Request.MaxTokens; m != nil && *m > 0 {
			n += int64(*m)
		}
		return n
	case rc.EmbeddingRequest != nil:
		return int64(len(rc.EmbeddingRequest.Input)/4 + 1)
	}
	return 0
}

// tokenHold is a token reservation: what was held, where, and the tightest
// token counter's remaining tokens after it.
type tokenHold struct {
	estimate  int64
	window    int64
	local     bool
	scope     int
	remaining int64
}

func (h tokenHold) encode() string {
	local := "0"
	if h.local {
		local = "1"
	}
	return strconv.FormatInt(h.estimate, 10) + "|" + strconv.FormatInt(h.window, 10) + "|" + local + "|" +
		strconv.Itoa(h.scope) + "|" + strconv.FormatInt(h.remaining, 10)
}

func decodeTokenHold(s string) (tokenHold, bool) {
	f := strings.Split(s, "|")
	if len(f) != 5 {
		return tokenHold{}, false
	}
	est, err1 := strconv.ParseInt(f[0], 10, 64)
	win, err2 := strconv.ParseInt(f[1], 10, 64)
	scope, err3 := strconv.Atoi(f[3])
	rem, err4 := strconv.ParseInt(f[4], 10, 64)
	if err1 != nil || err2 != nil || err3 != nil || err4 != nil {
		return tokenHold{}, false
	}
	return tokenHold{estimate: est, window: win, local: f[2] == "1", scope: scope, remaining: rem}, true
}

// settleTokens replaces a request's token reservation with the tokens it
// used: the response's usage when it has one; nothing when the request failed
// with no answer at all (an upstream error, or a later plugin refused it);
// the estimate when it was answered without usage (a stream that ended
// before the upstream reported it). The hold is removed, so a request is
// settled once, before the parallel post-plugins read the metadata.
func (p *Plugin) settleTokens(rc *models.RequestContext) {
	raw := rc.Metadata[metaTPMHold]
	delete(rc.Metadata, metaTPMHold)
	h, ok := decodeTokenHold(raw)
	if !ok {
		return
	}
	delta := int64(0)
	if used, known := usedTokens(rc); known {
		delta = used - h.estimate
	} else if rc.Response == nil && rc.EmbeddingResponse == nil && len(rc.Errors) > 0 {
		delta = -h.estimate
	}
	if delta != 0 {
		orgID := requestOrgID(rc)
		var keys [2]string
		n := 0
		if h.scope&scopeOrgTPM != 0 {
			keys[n] = orgCounter(orgID, "tpm")
			n++
		}
		if h.scope&scopeKeyTPM != 0 {
			keys[n] = orgCounterFor(orgID, "key", rc.Metadata["auth_key_id"], "tpm")
			n++
		}
		p.multi.Settle(keys[:n], h.window, delta, h.local)
	}
	remaining := h.remaining - delta
	if remaining < 0 {
		remaining = 0
	}
	rc.SetResponseHeader("x-ratelimit-remaining-tokens", strconv.FormatInt(remaining, 10))
}

// usedTokens is the request's token usage, when its response reported one. A
// withheld answer's usage counts: the provider gave it (answerUsage).
func usedTokens(rc *models.RequestContext) (int64, bool) {
	if u := answerUsage(rc); u != nil {
		if u.TotalTokens > 0 {
			return int64(u.TotalTokens), true
		}
		return int64(u.PromptTokens + u.CompletionTokens), true
	}
	if rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage != nil {
		u := rc.EmbeddingResponse.Usage
		if u.TotalTokens > 0 {
			return int64(u.TotalTokens), true
		}
		return int64(u.PromptTokens), true
	}
	return 0, false
}

// leaseTTL is how long a slot lives when nobody releases it: the request's
// deadline plus a minute, so a pod that dies mid-request frees its slot. A
// request with no deadline is held for at most defaultLeaseTTL.
func leaseTTL(ctx context.Context) time.Duration {
	if d, ok := ctx.Deadline(); ok {
		return time.Until(d) + time.Minute
	}
	return defaultLeaseTTL
}

const defaultLeaseTTL = 11 * time.Minute

func newLeaseID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func localFlag(local bool) string {
	if local {
		return "1"
	}
	return "0"
}

// releaseParallel gives back the request's in-flight slot, once: the hold is
// removed, so a second call does nothing.
func (p *Plugin) releaseParallel(rc *models.RequestContext) {
	raw := rc.Metadata[metaParallelHold]
	delete(rc.Metadata, metaParallelHold)
	id, local, ok := strings.Cut(raw, "|")
	if !ok || id == "" {
		return
	}
	key := orgCounterFor(requestOrgID(rc), "key", rc.Metadata["auth_key_id"], "parallel")
	p.conc.Release(key, id, local == "1")
}
