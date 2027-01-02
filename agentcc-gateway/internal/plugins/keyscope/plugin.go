// Package keyscope is the pipeline half of scoped keys (CN22c,
// internal/keyscope): a scoped key reaches the pipeline only through the key
// gate's admission, and a budgeted key makes no model call once its period's
// spend reaches its budget.
//
// The key gate (middleware.KeyAuthScoped) refuses a scoped key on every route
// outside its scope before any handler runs. A few pipeline routes are not
// key-gated (/v1beta's Gemini routes take x-goog-api-key or ?key=), so this
// plugin refuses a scoped key the key gate did not admit for this request
// (403 key_scope_denied). It also holds the per-key spend budget: refused
// before the provider call with 402 agent_key_budget_exhausted once the
// period's spend reaches the budget, and each call's cost (the cost plugin's
// "cost") added after it.
package keyscope

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"strconv"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/capability"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// Priority runs the plugin right after auth (20), which records the key it
// authenticated, and before RBAC (30), the cache (35) and every budget.
const Priority = 21

// PostPriority records the call's cost after credits (510) has settled the call:
// credits can replace the cost plugin's price, or let the call wait for its cost.
const PostPriority = 512

// Plugin is the scoped-key pipeline plugin.
type Plugin struct {
	keys     *auth.KeyStore
	spend    *ks.Spend
	reporter atomic.Pointer[ks.Reporter]
	now      func() time.Time
}

var _ finalcost.Booker = (*Plugin)(nil)

// New returns the plugin over the gateway's key store and a spend store.
func New(keys *auth.KeyStore, spend *ks.Spend) *Plugin {
	return &Plugin{keys: keys, spend: spend, now: time.Now}
}

// SetReporter sets where refusals are reported (the server's reporter, which
// the key gate also uses). Call before the server starts.
func (p *Plugin) SetReporter(r *ks.Reporter) { p.reporter.Store(r) }

func (p *Plugin) Name() string               { return "keyscope" }
func (p *Plugin) Priority() int              { return Priority }
func (p *Plugin) PostPriority() int          { return PostPriority }
func (p *Plugin) ShouldSkipOnCacheHit() bool { return true } // a cache hit cost nothing

// key is the key the auth plugin authenticated for rc, with its metadata,
// or nil.
func (p *Plugin) key(rc *models.RequestContext) (*auth.APIKey, map[string]string) {
	if p.keys == nil {
		return nil, nil
	}
	keyID := rc.Metadata["auth_key_id"]
	if keyID == "" {
		return nil, nil
	}
	key := p.keys.Get(keyID)
	if key == nil {
		return nil, nil
	}
	return key, p.keys.MetadataOf(key)
}

// ProcessRequest refuses a scoped key the key gate did not admit for this
// request, and a budgeted key whose period's budget is spent.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	key, metadata := p.key(rc)
	if key == nil {
		return pipeline.ResultContinue()
	}
	if sc := ks.Parse(metadata); sc.Restricted() {
		if id, ok := middleware.KeyIdentity(ctx); !ok || id.KeyID != key.ID {
			p.report(key.ID, ks.CodeScopeDenied, rc)
			return pipeline.ResultError(ks.ErrScopeDenied(sc, "the", routeOf(rc)))
		}
	}
	// A call that cannot spend, such as a delete, is not refused for a
	// spent budget: a key out of budget can still clean up the storage it
	// pays to keep. The scope check above still runs first.
	if rc.Flags.NoSpend {
		return pipeline.ResultContinue()
	}
	b, ok := ks.ParseBudget(metadata)
	if !ok {
		return pipeline.ResultContinue()
	}
	now := p.now()
	if spent := p.spend.Spent(metadata["org_id"], key.ID, b, now); b.Exhausted(spent) {
		p.report(key.ID, ks.CodeBudgetExhausted, rc)
		return pipeline.ResultError(ks.ErrBudgetExhausted(key.ID, b, spent, now))
	}
	return pipeline.ResultContinue()
}

// ProcessResponse adds the call's cost to a budgeted key's spend, whatever
// the call's outcome: a failed call the cost plugin priced was paid for.
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Flags.CacheHit || rc.Billing.WaitsForCost {
		return pipeline.ResultContinue()
	}
	// A search, OCR or similar call has its cost on rc by now. A key's budget does not
	// count these calls.
	if _, ok := capability.CallOf(rc); ok {
		return pipeline.ResultContinue()
	}
	key, metadata := p.key(rc)
	if key == nil {
		return pipeline.ResultContinue()
	}
	b, ok := ks.ParseBudget(metadata)
	if !ok {
		return pipeline.ResultContinue()
	}
	cost, err := strconv.ParseFloat(rc.Metadata["cost"], 64)
	if err != nil || !(cost > 0) || math.IsInf(cost, 0) {
		return pipeline.ResultContinue()
	}
	p.spend.Record(metadata["org_id"], key.ID, b, int64(math.Round(cost*1_000_000)), p.now())
	return pipeline.ResultContinue()
}

// booking is what a call that waits for its cost counts on. The gateway that settles it
// may have just started and not know the key yet.
type booking struct {
	KeyID  string `json:"key_id"`
	OrgID  string `json:"org_id"`
	Period string `json:"period"`
}

// Booking implements finalcost.Booker.
func (p *Plugin) Booking(rc *models.RequestContext) (json.RawMessage, error) {
	key, metadata := p.key(rc)
	if key == nil {
		return nil, nil
	}
	b, ok := ks.ParseBudget(metadata)
	if !ok {
		return nil, nil
	}
	return json.Marshal(booking{KeyID: key.ID, OrgID: metadata["org_id"], Period: b.Period})
}

// Keep implements finalcost.Booker: a key's budget holds nothing for a call.
func (p *Plugin) Keep(context.Context, json.RawMessage, time.Duration) error { return nil }

// Book implements finalcost.Booker: it adds the cost to the spend of the key's budget
// as that is now, or, for a key this gateway does not know, as it was at the call.
func (p *Plugin) Book(_ context.Context, id string, again bool, raw json.RawMessage, micros int64) error {
	var b booking
	if err := json.Unmarshal(raw, &b); err != nil {
		return err
	}
	budget := ks.Budget{Period: b.Period}
	if key := p.keys.Get(b.KeyID); key != nil {
		var ok bool
		if budget, ok = ks.ParseBudget(p.keys.MetadataOf(key)); !ok {
			return nil
		}
	}
	if !p.spend.RecordLate(id, again, b.OrgID, b.KeyID, budget, micros, p.now()) && again {
		return errors.New("Redis did not take it")
	}
	return nil
}

func (p *Plugin) report(keyID, code string, rc *models.RequestContext) {
	p.reporter.Load().Report(ks.Refusal{KeyID: keyID, Code: code, Method: "PIPELINE", Path: routeOf(rc)})
}

// routeOf names the request's endpoint for a refusal (the pipeline does not
// keep the HTTP route): its endpoint type and model.
func routeOf(rc *models.RequestContext) string {
	endpoint := rc.EndpointType
	if endpoint == "" {
		endpoint = "request"
	}
	return endpoint + " endpoint (model " + rc.Model + ")"
}
