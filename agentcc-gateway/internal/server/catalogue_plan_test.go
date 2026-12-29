package server

import (
	"context"
	"fmt"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestCAT2OperatorDeclaredMixedPlans(t *testing.T) {
	for _, surface := range managedSurfaces {
		for _, source := range []string{"request", "node"} {
			for _, reverse := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/%t", surface, source, reverse), func(t *testing.T) {
					g, ledger, _ := cat2OperatorGateway(t, true)
					primary, fallback := "openai/o1-pro", "google/lyria-3-pro-preview"
					if reverse {
						primary, fallback = fallback, primary
					}
					extra := ""
					if source == "request" {
						extra = fmt.Sprintf(`,"models":[%q]`, fallback)
					} else {
						g.srv.handlers.modelFallbacks.Store(routing.NewModelFallbacks(map[string][]string{primary: {fallback}}))
					}
					body := fmt.Sprintf(`{"model":%q,"max_tokens":64,"messages":[{"role":"user","content":"synthetic"}]%s}`, primary, extra)
					status := sendBillabilityBody(t, g, surface, body)
					acct, _ := ledger.Account(context.Background(), "org-m")
					want := 403
					if surface == "/v1/messages" && source == "request" {
						// Native Messages refuses the unsupported models[] field even
						// earlier than catalogue admission; it must still do no work.
						want = 400
					}
					if status != want || g.managed.calls() != 0 || acct.HeldMicros != 0 || acct.SpentMicros != 0 || len(ledger.Outbox("org-m")) != 0 {
						t.Fatalf("status=%d calls=%d account=%+v", status, g.managed.calls(), acct)
					}
				})
			}
		}
	}
}

// The chain of the name without the provider, when it mixes the two kinds of
// price: a healthy call is answered, and a failing one is not moved to the model
// of the other kind.
func TestCAT2PlainNameChainRefusesTheHopOnly(t *testing.T) {
	const primary, otherKind, sameKind = "o1-pro", "google/lyria-3-pro-preview", "openai/gpt-6-sol"
	for _, surface := range managedSurfaces {
		for _, tt := range []struct {
			name, fallback string
			fails          bool
			status, calls  int
		}{
			{"healthy", otherKind, false, 200, 1},
			{"failing", otherKind, true, 502, 1},
			{"failing, with a model of the same kind", sameKind, true, 200, 2},
		} {
			t.Run(surface+" "+tt.name, func(t *testing.T) {
				g, ledger, _ := cat2OperatorGateway(t, true)
				// "openai" counts as a provider only when the gateway has one.
				openrouter, _ := g.srv.handlers.registry.GetProvider("openrouter")
				g.srv.handlers.registry.RegisterProvider("openai", openrouter, []string{"other"})
				org := managedOptIn()
				org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{primary: {tt.fallback}}}
				g.srv.handlers.tenantStore.Set("org-m", org)
				if tt.fails {
					g.managed.failFor.Store("openai/"+primary, http.StatusServiceUnavailable)
				}
				status := sendBillabilityBody(t, g, surface,
					fmt.Sprintf(`{"model":%q,"max_tokens":64,"messages":[{"role":"user","content":"synthetic"}]}`, "openai/"+primary))
				acct, _ := ledger.Account(context.Background(), "org-m")
				if status != tt.status || g.managed.calls() != tt.calls || acct.HeldMicros != 0 || (acct.SpentMicros > 0) != (tt.status == 200) {
					t.Fatalf("status=%d calls=%d account=%+v", status, g.managed.calls(), acct)
				}
			})
		}
	}
}
