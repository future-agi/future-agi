package server

import (
	"fmt"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A request served on the org's own key (byok) whose primary times out or
// answers 503 moves down the org's model fallback chain in byok only. A
// managed candidate in that chain (a Future AGI model billed to credits) is
// refused before it is judged, held or sent (mixed_billing.go), even though
// the org is opted in to Future AGI models and holds credit. The client gets
// the byok primary's own failure, and the org's credit account ends with
// nothing held or spent. Each mode runs with the org's provider failover on
// and off, so both the failover chain and the direct chain are covered.

// byokManagedRefusalTrace is what the request showed the hook observer: how
// many hop holds it took, and its attempts and skipped-hop record. Within one
// request both only grow, so the largest snapshot seen is the final one.
type byokManagedRefusalTrace struct {
	mu       sync.Mutex
	reserves int
	attempts []models.Attempt
	skipped  int
	skips    []models.SkippedHop
}

func traceBYOKManagedRefusal(g *managedTestGateway) *byokManagedRefusalTrace {
	tr := &byokManagedRefusalTrace{}
	g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
		var attempts []models.Attempt
		var skipped int
		var skips []models.SkippedHop
		if rc != nil {
			attempts = rc.AttemptsSnapshot()
			skipped, skips = rc.SkippedHops()
		}
		tr.mu.Lock()
		defer tr.mu.Unlock()
		if hook == hookReserveAdd {
			tr.reserves++
		}
		if rc == nil {
			return
		}
		if len(attempts) >= len(tr.attempts) {
			tr.attempts = attempts
		}
		if skipped >= tr.skipped {
			tr.skipped, tr.skips = skipped, skips
		}
	}
	return tr
}

func (tr *byokManagedRefusalTrace) snapshot() (int, []models.Attempt, int, []models.SkippedHop) {
	tr.mu.Lock()
	defer tr.mu.Unlock()
	return tr.reserves, append([]models.Attempt(nil), tr.attempts...), tr.skipped, append([]models.SkippedHop(nil), tr.skips...)
}

func TestModelFallback_BYOKNeverFallsBackToManagedCredits(t *testing.T) {
	t.Parallel()

	for _, mode := range []string{"timeout_nonstream", "timeout_stream", "upstream_503"} {
		for _, providerFailover := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/provider_failover=%v", mode, providerFailover), func(t *testing.T) {
				// The org's own key serves org-model on operator; the chain's
				// next model is a managed one on the openrouter provider.
				org := mixedHopOrg()
				org.Routing = &tenant.RoutingConfig{
					FallbackEnabled: true,
					ModelFallbacks: map[string][]string{
						mixedHopOwn: {mixedHopManaged},
					},
					ModelTimeouts: map[string]string{
						mixedHopOwn:     "35ms",
						mixedHopManaged: "2s",
					},
				}
				if providerFailover {
					org.Routing.Failover = &tenant.FailoverConfig{
						Enabled:       true,
						OnTimeout:     true,
						OnStatusCodes: []int{429, 500, 502, 503, 504},
					}
				}
				g := newManagedTestGateway(t, org)
				// Opted in and funded: the managed candidate is refused for
				// its billing mode, not for want of credit.
				g.grant(t, "org-m", 1_000_000)

				if mode == "upstream_503" {
					g.operator.failFor.Store(mixedHopOwn, http.StatusServiceUnavailable)
				} else {
					hang := upstreamStream(func(_ http.ResponseWriter, r *http.Request, _ string) {
						select {
						case <-time.After(2 * time.Second):
						case <-r.Context().Done():
						}
					})
					g.operator.responseWith.Store(&hang)
					g.operator.streamWith.Store(&hang)
				}
				tr := traceBYOKManagedRefusal(g)

				w := g.chat(t, mixedHopChat(mixedHopOwn, "")(mode == "timeout_stream"), nil)
				body := w.Body.String()
				reserves, attempts, skipped, skips := tr.snapshot()

				// (a) The managed upstream is never sent the request; the byok
				// primary was, on the org's own key.
				if n := g.managed.calls(); n != 0 {
					t.Fatalf("%s: managed upstream got %d requests, want 0; status = %d, body = %s", mode, n, w.Code, body)
				}
				if g.operator.calls() < 1 || g.operator.lastAuth() != "Bearer org-operator-key" {
					t.Fatalf("%s: own-key upstream calls = %d, last auth = %q; want the primary sent on the org's key", mode, g.operator.calls(), g.operator.lastAuth())
				}
				// The managed candidate was reached and refused for its billing
				// mode: it is in the skipped-hop record, not among the attempts.
				want := models.SkippedHop{Kind: models.AttemptModelFallback, Reason: models.ReasonPolicy,
					Provider: "openrouter", Model: mixedHopManaged, CredentialType: models.CredentialManaged}
				found := false
				for _, s := range skips {
					found = found || s == want
				}
				if skipped < 1 || !found {
					t.Fatalf("%s: skipped hops %d %+v; want %+v among them", mode, skipped, skips, want)
				}
				if len(attempts) < 1 || attempts[0].CredentialType != models.CredentialBYOK || attempts[0].Outcome == models.OutcomeSuccess {
					t.Fatalf("%s: attempts %+v; want the failed byok primary first", mode, attempts)
				}
				for _, a := range attempts {
					if a.CredentialType == models.CredentialManaged {
						t.Fatalf("%s: attempt %+v made on managed credits; want none", mode, a)
					}
				}

				// (b) The client gets the byok primary's own failure: a 504
				// gateway_timeout for a timeout, a 502 provider_503 naming the
				// org's provider for an upstream 503. Never a managed answer.
				wantStatus, wantCode := http.StatusGatewayTimeout, `"code":"gateway_timeout"`
				if mode == "upstream_503" {
					wantStatus, wantCode = http.StatusBadGateway, `"code":"provider_503"`
				}
				if w.Code != wantStatus || !strings.Contains(body, wantCode) {
					t.Fatalf("%s: status = %d, body = %s; want %d with %s", mode, w.Code, body, wantStatus, wantCode)
				}
				if mode == "upstream_503" && (!strings.Contains(body, `"provider":"operator"`) || !strings.Contains(body, `"provider_status":503`)) {
					t.Errorf("%s: body = %s; want the failure attributed to the org's provider operator", mode, body)
				}
				if strings.Contains(body, `"object":"chat.completion`) || strings.Contains(w.Header().Get("x-agentcc-model-used"), mixedHopManaged) {
					t.Errorf("%s: a managed answer reached the client: x-agentcc-model-used = %q, body = %s", mode, w.Header().Get("x-agentcc-model-used"), body)
				}

				// (c) No credit hold is taken for the refused hop, and the org's
				// account ends with nothing held, spent or settled.
				if reserves != 0 {
					t.Errorf("%s: ReserveAdd ran %d times; want no hold for the refused managed hop", mode, reserves)
				}
				if spent, held := settledAccount(t, g); spent != 0 || held != 0 {
					t.Errorf("%s: account spent = %d, held = %d; want 0 and 0", mode, spent, held)
				}
				for _, rec := range g.outbox("org-m") {
					if rec["kind"] == "spend" {
						t.Errorf("%s: settlement %v; want no spend for a byok request", mode, rec)
					}
				}
			})
		}
	}
}
