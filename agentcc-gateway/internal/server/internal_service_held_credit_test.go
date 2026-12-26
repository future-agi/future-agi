package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The platform's own calls get refusals without a reason. It tells credit that
// other running calls hold from too little credit by Retry-After alone, and
// sends the call again only then.
func TestInternalServiceHeldCreditIsToldByRetryAfter(t *testing.T) {
	for _, tc := range []struct {
		name       string
		held       int64
		retryAfter string
	}{
		{"other calls hold the credit", 9_999_999, "2"},
		{"too little credit", 0, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sum := sha256.Sum256([]byte(identTestBearer))
			t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", hex.EncodeToString(sum[:]))
			t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT", "")
			t.Setenv("AGENTCC_INTERNAL_SERVICE_ORG", "")
			g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
				configure: func(cfg *config.Config) { cfg.Security.InternalListenAddr = "127.0.0.1:0" },
			})
			if err := g.tenants.Set("org-named", managedOptIn()); err != nil {
				t.Fatal(err)
			}
			g.ledger.SetMicros("org-named", tc.held+1)
			if tc.held > 0 {
				res, err := g.ledger.Reserve(context.Background(), "org-named", "another-call", tc.held, time.Minute, billing.ReserveNew)
				if err != nil || res.Status != billing.ReserveOK {
					t.Fatalf("hold of the other call: %+v, %v", res, err)
				}
			}

			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
			r.Header.Set("Authorization", "Bearer "+identTestBearer)
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("X-Org-Id", "org-named")
			r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
			r.Header.Set("x-agentcc-billing-mode", "managed")
			w := httptest.NewRecorder()
			g.srv.internalServer.Handler.ServeHTTP(w, r)

			var body struct {
				Error map[string]any `json:"error"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			_, reason := body.Error["metadata"]
			if w.Code != http.StatusPaymentRequired || body.Error["code"] != "managed_credits_insufficient" || reason {
				t.Fatalf("refusal = %d %s", w.Code, w.Body)
			}
			if got := w.Header().Values("Retry-After"); strings.Join(got, ",") != tc.retryAfter {
				t.Errorf("Retry-After = %q, want %q", got, tc.retryAfter)
			}
			if got := w.Header().Get("x-agentcc-dispatched"); got != "false" {
				t.Errorf("x-agentcc-dispatched = %q, want false", got)
			}
			if g.managed.calls() != 0 {
				t.Errorf("a refused call reached the provider %d times", g.managed.calls())
			}
		})
	}
}
