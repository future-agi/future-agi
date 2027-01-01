package capability

import (
	"context"
	"fmt"
	"net/http"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// recordingGuard writes down what it is asked, and refuses with refusal.
type recordingGuard struct {
	refusal *models.APIError
	seen    []string
}

func (g *recordingGuard) Admit(_ context.Context, org, key string, micros int64, holdID string) *models.APIError {
	g.seen = append(g.seen, fmt.Sprintf("admit %s %s %s %d", org, key, holdID, micros))
	return g.refusal
}

func (g *recordingGuard) Settle(_ context.Context, org, holdID string, micros int64) {
	g.seen = append(g.seen, fmt.Sprintf("settle %s %s %d", org, holdID, micros))
}

func (g *recordingGuard) Void(_ context.Context, org, holdID string) {
	g.seen = append(g.seen, fmt.Sprintf("void %s %s", org, holdID))
}

// While the org's managed spend is paused, a managed call is refused before its
// hold and its vendor. A call on the org's own key costs no credit and is served.
func TestSpendGuardRefusesAManagedCallBeforeItsHold(t *testing.T) {
	paused := models.ErrPaymentRequired(models.ErrTypePaymentRequired, "managed_spend_paused", "paused", models.PaymentMeta{})
	guard := &recordingGuard{refusal: paused}
	ledger := &recordingLedger{Ledger: testLedger(t)}
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t)[:1], managed: []string{"echo-a"}, ledger: ledger, markupBps: 500})
	tc.opts.SpendGuard = guard
	grant(t, ledger, testOrg, 100_000)

	rc, _, err := tc.call(t, "req-paused", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true)})
	wantAPIError(t, err, http.StatusPaymentRequired, "managed_spend_paused")
	if n := tc.vendors.count("echo-a"); n != 0 || len(ledger.holds) != 0 {
		t.Fatalf("%d vendor calls and holds %+v, want none", n, ledger.holds)
	}
	if acct := account(t, ledger, testOrg); acct.SpentMicros != 0 || acct.HeldMicros != 0 {
		t.Fatalf("account = %+v, want nothing spent or held", acct)
	}
	Publish(rc)
	if rc.Billing.BilledMicros != 0 || rc.AttemptCount() != 1 {
		t.Fatalf("billed %d micros in %d attempts, want 0 in the refused one", rc.Billing.BilledMicros, rc.AttemptCount())
	}

	if _, _, err := tc.call(t, "req-own-key", "echo", Request{Org: withBYOK(orgConfig("echo", []string{"echo-a"}, false), "echo-a")}); err != nil {
		t.Fatalf("a call on the org's own key: %v", err)
	}
	if want := []string{"admit " + testOrg + " key-1 req-paused.1 1050"}; !slices.Equal(guard.seen, want) {
		t.Fatalf("the guard saw %q, want %q", guard.seen, want)
	}
}

// Every admission is corrected once, by what the call was billed.
func TestSpendGuardAdmissionEndsWithTheCall(t *testing.T) {
	for name, tt := range map[string]struct {
		credit int64
		status int // the vendor's answer, 0 for a served call
		want   string
	}{
		"served":              {credit: 100_000, want: "settle " + testOrg + " req.1 1050"},
		"credit does not fit": {credit: 1, want: "void " + testOrg + " req.1"},
		"refused by the vendor": {credit: 100_000, status: http.StatusBadRequest,
			want: "void " + testOrg + " req.1"},
	} {
		t.Run(name, func(t *testing.T) {
			guard := &recordingGuard{}
			ledger := testLedger(t)
			tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t)[:1], managed: []string{"echo-a"}, ledger: ledger, markupBps: 500})
			tc.opts.SpendGuard = guard
			grant(t, ledger, testOrg, tt.credit)
			if tt.status != 0 {
				tc.vendors.fail("echo-a", tt.status)
			}
			_, _, err := tc.call(t, "req", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true)})
			if (err == nil) != (name == "served") {
				t.Fatalf("err = %v", err)
			}
			if want := []string{"admit " + testOrg + " key-1 req.1 1050", tt.want}; !slices.Equal(guard.seen, want) {
				t.Fatalf("the guard saw %q, want %q", guard.seen, want)
			}
		})
	}
}
