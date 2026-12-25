package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"sort"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// nextCallProbe asks what the next call gets while a request is under way.
type nextCallProbe struct {
	refusingPlugin
	probe func(ctx context.Context, rc *models.RequestContext)
}

func (p *nextCallProbe) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.probe(ctx, rc)
	return pipeline.ResultContinue()
}

// Asking what the next call gets changes nothing: not the request, not the
// accounts, not the credits, and it calls no provider.
func TestAskingForTheNextCallChangesNothing(t *testing.T) {
	const model = "anthropic/claude-sonnet-5.5"
	g := newRestingGateway(t, managedOptIn())
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	quota := g.srv.accountPoolMgr.Quota()
	var ids []string
	for _, owner := range []string{"one", "two"} {
		ids = append(ids, g.connect(t, owner, accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
			r.Provider, r.Models, r.DailyTokenCap = "openrouter", []string{model}, 100000
		}))
	}
	state := func(rc *models.RequestContext) string {
		req, err := json.Marshal(rc.Request)
		if err != nil {
			t.Fatal(err)
		}
		out := fmt.Sprint(rc.Model, rc.ResolvedModel, rc.RoutedModel, rc.Provider, string(req), rc.Metadata, rc.RequestHeaders,
			rc.ResponseHeaders(), rc.AttemptsSnapshot(), rc.SkippedHopCount(), rc.Errors, rc.Flags, rc.Billing,
			quota.ReservationAccount(rc.Metadata[accountPoolReservationKey]), g.account(t, "org-m"), g.calls.Load(), g.managed.calls())
		for _, id := range ids {
			view, err := json.Marshal(quota.Snapshot(&accountpool.Account{ID: id, DailyTokenCap: 100000}))
			if err != nil {
				t.Fatal(err)
			}
			// What is held on the account: a cap refuses until it is above that.
			holds := sort.Search(100000, func(n int) bool {
				hold, ok := quota.Reserve(&accountpool.Account{ID: id, DailyTokenCap: int64(n + 1)}, 1, 0)
				quota.Release(hold)
				return ok
			})
			out += fmt.Sprintf(" %s holds=%d", view, holds)
		}
		return out
	}
	asked := 0
	g.srv.handlers.engine = pipeline.NewEngine(&nextCallProbe{probe: func(ctx context.Context, rc *models.RequestContext) {
		// First the other account is free, then only the credits are left, then nothing.
		for i, want := range []bool{true, true, false} {
			switch i {
			case 1:
				quota.SetCooldown(ids[0], time.Minute, "rate_limited_429")
				quota.SetCooldown(ids[1], time.Minute, "rate_limited_429")
			case 2:
				setPoolFallback(t, g, false)
			}
			before := state(rc)
			if got := g.srv.handlers.nextCallServed(ctx, rc); got != want {
				t.Errorf("step %d: the next call is served = %v, want %v", i, got, want)
			}
			if after := state(rc); after != before {
				t.Errorf("step %d: asking changed\n%s\nto\n%s", i, before, after)
			}
			asked++
		}
	}})
	if w := g.post(g.key(t, "alice", nil, nil), "/v1/chat/completions", restingChat(model)); w.Code != http.StatusOK || asked != 3 {
		t.Fatalf("status = %d after %d questions, want 200 after 3; body=%s", w.Code, asked, w.Body.String())
	}
	if g.calls.Load() != 1 || g.managed.calls() != 0 {
		t.Fatalf("the account got %d calls and the credits %d, want 1 and 0", g.calls.Load(), g.managed.calls())
	}
}
