package keyscope

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The cleanup deletes that run with rc.Flags.NoSpend.
var noSpendDeletes = []struct{ endpoint, path string }{
	{"vector_stores", "/v1/vector_stores/vs_1"},
	{"files", "/v1/files/file_1"},
	{"vector_stores", "/v1/vector_stores/vs_1/files/file_1"},
}

const (
	rawNoSpendOwner  = "sk-agentcc-plugin-nospend-owner"
	rawNoSpendScoped = "sk-agentcc-plugin-nospend-scoped"
)

// noSpendStore holds two keys with a spent $1.00 budget: one with no scope,
// which the key gate admits on the delete routes, and one scoped to the
// model routes, which it does not.
func noSpendStore(t *testing.T) (*auth.KeyStore, *auth.APIKey, *auth.APIKey) {
	t.Helper()
	budget := map[string]string{"org_id": "org-1", ks.MetaBudgetLimitUSD: "1.00", ks.MetaBudgetPeriod: "monthly"}
	scoped := map[string]string{ks.MetaScopes: "models"}
	for k, v := range budget {
		scoped[k] = v
	}
	store := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Name: "owner", Key: rawNoSpendOwner, Metadata: budget},
		{Name: "scoped", Key: rawNoSpendScoped, Metadata: scoped},
	}})
	return store, store.Lookup(rawNoSpendOwner), store.Lookup(rawNoSpendScoped)
}

// spendAll exhausts key's budget through the plugin's own accounting.
func spendAll(t *testing.T, p *Plugin, ctx context.Context, key *auth.APIKey) {
	t.Helper()
	rc := rcFor(key)
	if res := p.ProcessRequest(ctx, rc); res.Error != nil {
		t.Fatalf("first call refused: %v", res.Error)
	}
	rc.Metadata["cost"] = "1.00"
	p.ProcessResponse(ctx, rc)
}

// admittedOn is the context the key gate leaves for raw on method path, or
// nil when the gate refuses it there (with the gate's status).
func admittedOn(store *auth.KeyStore, raw, method, path string) (context.Context, int) {
	var ctx context.Context
	gate := middleware.KeyAuthScoped(store, true, nil, middleware.KeyScopes{MCPRoot: "/mcp"})
	w := httptest.NewRecorder()
	gate(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) { ctx = r.Context() })).
		ServeHTTP(w, withKey(httptest.NewRequest(method, path, nil), raw))
	return ctx, w.Code
}

func deleteRC(key *auth.APIKey, endpoint string) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.Metadata["auth_key_id"] = key.ID
	rc.EndpointType = endpoint
	rc.Flags.NoSpend = true
	return rc
}

// A key out of budget can still delete the vector stores and files it owns:
// a delete spends nothing.
func TestOutOfBudgetKeyCanDeleteItsOwnStorage(t *testing.T) {
	store, owner, _ := noSpendStore(t)
	p := New(store, ks.NewSpend(nil))
	now := time.Date(2026, 11, 25, 12, 0, 0, 0, time.UTC)
	p.now = func() time.Time { return now }
	spendAll(t, p, admitted(t, store, rawNoSpendOwner), owner)

	for _, d := range noSpendDeletes {
		ctx, status := admittedOn(store, rawNoSpendOwner, http.MethodDelete, d.path)
		if ctx == nil {
			t.Fatalf("the key gate refused the owner's DELETE %s: %d", d.path, status)
		}
		if res := p.ProcessRequest(ctx, deleteRC(owner, d.endpoint)); res.Error != nil {
			status, code, _ := refusal(t, res.Error)
			t.Errorf("DELETE %s by a key out of budget: refused %d %s, want it to pass", d.path, status, code)
		}
	}
}

// The scope check still runs before the no-spend pass: a key that may not
// reach a delete route is refused there exactly as before.
func TestNoSpendDeleteStillChecksTheScope(t *testing.T) {
	store, _, scoped := noSpendStore(t)
	p := New(store, ks.NewSpend(nil))
	now := time.Date(2026, 11, 25, 12, 0, 0, 0, time.UTC)
	p.now = func() time.Time { return now }
	spendAll(t, p, admitted(t, store, rawNoSpendScoped), scoped)

	for _, d := range noSpendDeletes {
		// The key gate refuses the scoped key on the delete route.
		if ctx, status := admittedOn(store, rawNoSpendScoped, http.MethodDelete, d.path); ctx != nil || status != http.StatusForbidden {
			t.Errorf("the key gate on DELETE %s for a models-scoped key: admitted=%v status %d, want refused 403", d.path, ctx != nil, status)
		}

		// Where no key gate admitted it (or another key's admission is in
		// the context), the plugin refuses the delete with the same 403 it
		// gives a call that could spend.
		for name, ctx := range map[string]context.Context{
			"no admission":            context.Background(),
			"another key's admission": admitted(t, store, rawNoSpendOwner),
		} {
			res := p.ProcessRequest(ctx, deleteRC(scoped, d.endpoint))
			if res.Error == nil {
				t.Errorf("DELETE %s, %s: a scoped key the gate did not admit passed", d.path, name)
				continue
			}
			spend := deleteRC(scoped, d.endpoint)
			spend.Flags.NoSpend = false
			want := p.ProcessRequest(ctx, spend)
			gotStatus, gotCode, _ := refusal(t, res.Error)
			wantStatus, wantCode, _ := refusal(t, want.Error)
			if gotStatus != http.StatusForbidden || gotCode != ks.CodeScopeDenied ||
				gotStatus != wantStatus || gotCode != wantCode || res.Error.Message != want.Error.Message {
				t.Errorf("DELETE %s, %s: refused %d %s %q, want the scope refusal %d %s %q",
					d.path, name, gotStatus, gotCode, res.Error.Message, wantStatus, wantCode, want.Error.Message)
			}
		}
	}
}

// The no-spend pass is for no-spend calls only: the same key out of budget
// is still refused a call that can spend.
func TestOutOfBudgetKeyIsStillRefusedASpendCall(t *testing.T) {
	store, owner, _ := noSpendStore(t)
	p := New(store, ks.NewSpend(nil))
	now := time.Date(2026, 11, 25, 12, 0, 0, 0, time.UTC)
	p.now = func() time.Time { return now }
	ctx := admitted(t, store, rawNoSpendOwner)
	spendAll(t, p, ctx, owner)

	// A delete passes first, so the refusal below is not left over from it.
	if res := p.ProcessRequest(ctx, deleteRC(owner, "vector_stores")); res.Error != nil {
		t.Fatalf("a delete was refused: %v", res.Error)
	}
	for _, rc := range []*models.RequestContext{
		rcFor(owner),
		func() *models.RequestContext { // a vector-store write or search
			rc := deleteRC(owner, "vector_stores")
			rc.Flags.NoSpend = false
			return rc
		}(),
	} {
		res := p.ProcessRequest(ctx, rc)
		if res.Error == nil {
			t.Fatalf("a %s call by a key out of budget reached the provider", rc.EndpointType)
		}
		if status, code, _ := refusal(t, res.Error); status != http.StatusPaymentRequired || code != ks.CodeBudgetExhausted {
			t.Fatalf("%s refusal %d %s, want 402 %s", rc.EndpointType, status, code, ks.CodeBudgetExhausted)
		}
	}
}
