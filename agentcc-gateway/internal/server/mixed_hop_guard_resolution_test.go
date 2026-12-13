package server

// MIXED-HOP-GUARD-1 at resolution time: a request routed to the org's own
// provider that cannot be built (here an unusable base_url) is billed on the
// org's own key, so the model fallback that resolution takes is held to that
// mode as every other hop is. A managed model in its fallback plan is a
// recorded cross-mode skip, never served on Future AGI credits.

import (
	"fmt"
	"net/http"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestMixedHopGuardRefusesManagedFallbackWhenOwnProviderCannotBeBuilt(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			org := mixedHopOrg()
			// Refused when the org's provider is built: not an http(s) URL, so
			// no resolver is involved.
			org.Providers["operator"].BaseURL = "ftp://files.example.com"
			g := newManagedTestGateway(t, org)
			g.grant(t, "org-m", 1_000_000)

			var (
				mu      sync.Mutex
				skipped int
				skips   []models.SkippedHop
			)
			g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
				if rc == nil || hook != hookIdempotencyFinish {
					return
				}
				mu.Lock()
				defer mu.Unlock()
				skipped, skips = rc.SkippedHops()
			}

			body := mixedHopChat(mixedHopOwn, `,"models":["`+mixedHopManaged+`"]`)(stream)
			w := g.chat(t, body, nil)

			if w.Code == http.StatusOK {
				t.Fatalf("status 200: the managed fallback served a byok request whose own provider could not be built. body %s", w.Body)
			}
			if n := g.managed.calls(); n != 0 {
				t.Fatalf("the managed fallback was dispatched %d times; want never", n)
			}
			if spent, held := settledAccount(t, g); spent != 0 || held != 0 {
				t.Fatalf("account spent %d held %d; want nothing held or spent", spent, held)
			}
			for _, rec := range g.outbox("org-m") {
				if rec["kind"] == "spend" {
					t.Fatalf("outbox %v: the refused fallback's request was billed", g.outbox("org-m"))
				}
			}
			mu.Lock()
			defer mu.Unlock()
			if skipped < 1 || len(skips) < 1 {
				t.Fatalf("skipped hops %d %+v; want the managed fallback recorded as a cross-mode skip", skipped, skips)
			}
			first := skips[0]
			if first.Reason != models.ReasonPolicy || first.CredentialType != models.CredentialManaged || first.Model != mixedHopManaged {
				t.Fatalf("first skipped hop %+v; want the managed %s refused for policy", first, mixedHopManaged)
			}
		})
	}
}
