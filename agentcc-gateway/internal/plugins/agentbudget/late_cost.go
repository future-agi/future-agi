package agentbudget

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// waits reports whether rc's call is settled when its cost is known. A strict run is
// not: it refuses every stream (budget.QualifyCapChat), and only a stream waits.
func waits(rc *models.RequestContext, st *runState) bool {
	return rc.Billing.WaitsForCost && st.strict == nil
}

// booking is what a call that waits for its cost holds in its run.
type booking struct {
	Org   string        `json:"org"`
	Scope string        `json:"scope"`
	Hold  string        `json:"hold"`
	More  []string      `json:"more,omitempty"` // runState.moreHolds
	TTL   time.Duration `json:"scope_ttl"`
	// OwnKeyMicros is what its attempts on an own key cost, which credits do not charge.
	OwnKeyMicros int64 `json:"own_key_micros,omitempty"`
}

// Booking implements finalcost.Booker.
func (p *Plugin) Booking(rc *models.RequestContext) (json.RawMessage, error) {
	v, ok := p.states.Load(rc)
	if !ok {
		return nil, nil
	}
	st := v.(*runState)
	if !st.reserved || st.strict != nil {
		return nil, nil
	}
	return json.Marshal(booking{Org: st.org, Scope: st.scope, Hold: st.holdID, More: st.moreHolds, TTL: st.pol.scopeTTL,
		OwnKeyMicros: ownKeyCost(rc.AttemptsSnapshot())})
}

// Keep implements finalcost.Booker.
func (p *Plugin) Keep(ctx context.Context, raw json.RawMessage, ttl time.Duration) error {
	var b booking
	if err := json.Unmarshal(raw, &b); err != nil || p.deps.Store == nil {
		return err
	}
	var lost error
	for _, id := range append(b.More, b.Hold) {
		if held, err := p.deps.Store.Extend(ctx, b.Org, b.Scope, id, ttl, scopeTTL(b.TTL)); err != nil {
			lost = errors.Join(lost, err)
		} else if !held {
			lost = errors.Join(lost, fmt.Errorf("the run no longer holds %s", id))
		}
	}
	return lost
}

// Book implements finalcost.Booker. A run that was stopped while the call waited
// counts it too.
func (p *Plugin) Book(ctx context.Context, id string, _ bool, raw json.RawMessage, micros int64) error {
	var b booking
	if err := json.Unmarshal(raw, &b); err != nil {
		return err
	}
	_, err := p.runScopes().SettleLate(ctx, id, b.Org, b.Scope, b.Hold, micros+b.OwnKeyMicros, b.TTL)
	for _, id := range b.More { // after the cost is counted, so that no other call takes it first
		if _, voidErr := p.runScopes().Void(ctx, b.Org, b.Scope, id, b.TTL); voidErr != nil {
			err = errors.Join(err, voidErr)
		}
	}
	return err
}
