package capability

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// failingAdapter answers every call with err.
func failingAdapter(err error) Adapter {
	return AdapterFunc(func(context.Context, VendorCall) (VendorResponse, error) { return VendorResponse{}, err })
}

// failedOutbox runs one managed call whose vendor fails with err, on a card
// that is (or is not) free_on_failure, and returns the outbox.
func failedOutbox(t *testing.T, freeOnFailure bool, err error) []map[string]string {
	t.Helper()
	ledger := testLedger(t)
	c := card("echo", "echo-a", 0.002, func(c *Card) { c.SKUs[0].FreeOnFailure = freeOnFailure })
	tc := newTestCore(t, coreSetup{capability: "echo", class: ClassNone, cards: []*Card{c}, managed: []string{"echo-a"},
		ledger: ledger, markupBps: 500, adapters: map[string]Adapter{"echo-a": failingAdapter(err)}})
	grant(t, ledger, testOrg, 100_000)
	if _, _, e := tc.call(t, "req-f", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true)}); e == nil {
		t.Fatal("a failed call succeeded")
	}
	if acct := account(t, ledger, testOrg); acct.HeldMicros != 0 {
		t.Fatalf("hold left open: %+v", acct)
	}
	return outbox(t, ledger, testOrg)
}

// (f) A dispatched call is voided only when the card is free_on_failure AND the
// vendor returned a definitive failure status.
func TestFinishFailedHoldVoidsDefinitiveFailureOnFreeOnFailureCard(t *testing.T) {
	for _, status := range []int{http.StatusBadRequest, http.StatusTooManyRequests, http.StatusInternalServerError, http.StatusServiceUnavailable} {
		out := failedOutbox(t, true, &VendorError{Status: status, Message: "refused"})
		if len(out) != 1 || out[0]["kind"] != "void" {
			t.Fatalf("status %d: outbox = %v, want one void", status, out)
		}
	}
}

func TestFinishFailedHoldSettlesAmbiguousStatusAtEstimate(t *testing.T) {
	for _, status := range []int{http.StatusRequestTimeout, http.StatusBadGateway, http.StatusGatewayTimeout} {
		out := failedOutbox(t, true, &VendorError{Status: status, Message: "ambiguous"})
		if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["usage_estimated"] != "1" || out[0]["billed_micros"] != "0" {
			t.Fatalf("status %d: outbox = %v, want one estimated $0 spend (free_on_failure), never a void", status, out)
		}
	}
}

func TestFinishFailedHoldSettlesDefinitiveFailureWhenCardBillsFailures(t *testing.T) {
	out := failedOutbox(t, false, &VendorError{Status: http.StatusInternalServerError, Message: "refused"})
	if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["billed_micros"] != "2100" {
		t.Fatalf("outbox = %v, want one 2100-micro spend, never a void", out)
	}
}

func TestFinishFailedHoldSettlesVendorBilledFailure(t *testing.T) {
	out := failedOutbox(t, true, &VendorError{Status: http.StatusBadRequest, Billed: true, Message: "billed"})
	if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["billed_micros"] != "2100" {
		t.Fatalf("outbox = %v, want one 2100-micro spend", out)
	}
}

func TestFinishFailedHoldSettlesNoAnswerAndCancelAfterDispatch(t *testing.T) {
	for name, err := range map[string]error{
		"no answer":               &VendorError{Message: "connection reset"},
		"cancel after dispatch":   context.Canceled,
		"deadline after dispatch": context.DeadlineExceeded,
	} {
		out := failedOutbox(t, true, err)
		if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["usage_estimated"] != "1" {
			t.Fatalf("%s: outbox = %v, want one estimated spend, never a void", name, out)
		}
	}
}

func TestDefinitiveFailureStatuses(t *testing.T) {
	for status, want := range map[int]bool{400: true, 401: true, 404: true, 429: true, 500: true, 501: true, 503: true,
		408: false, 499: false, 502: false, 504: false, 522: false, 0: false, 200: false} {
		if got := definitiveFailure(status); got != want {
			t.Errorf("definitiveFailure(%d) = %v, want %v", status, got, want)
		}
	}
}

// (c) A caller that names no workspace gets the calling key's workspace for the
// per-workspace managed switch: the override reaches Do and ManagedAvailable.
func TestKeyWorkspaceDrivesThePerWorkspaceOverride(t *testing.T) {
	for _, tt := range []struct {
		name, keyWorkspace string
		served             bool
	}{
		{"key in a workspace switched off", "ws-1", false},
		{"key in another workspace follows the org", "ws-2", true},
		// An org that switches managed tools per workspace cannot show an
		// org-wide grant is outside ws-1: managed fails closed.
		{"an org-wide grant (\"-\") is not a known workspace", "-", false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			ledger := testLedger(t)
			tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
			grant(t, ledger, testOrg, 100_000)
			org := managedSwitch(toolsOnlyOrg(), true, map[string]bool{"ws-1": false})
			rc := newRC(t, "req-ws")
			rc.Metadata["key_workspace_id"] = tt.keyWorkspace
			_, err := tc.Do(context.Background(), rc, "echo", Request{Org: org}) // no Request.Workspace
			if got := err == nil; got != tt.served {
				t.Fatalf("served = %v (%v), want %v", got, err, tt.served)
			}
			if avail := tc.ManagedAvailable(rc, "echo", "echo-a", Request{Org: org}); avail != tt.served {
				t.Fatalf("ManagedAvailable = %v, want %v", avail, tt.served)
			}
			if !tt.served {
				apiErr, ok := err.(*models.APIError)
				if tt.keyWorkspace == "-" {
					if !ok || apiErr.Status != http.StatusServiceUnavailable || reasonOf(apiErr) != ReasonWorkspaceUnresolved {
						t.Fatalf("error %v, want 503 workspace_unresolved", err)
					}
				} else if !ok || apiErr.Status != http.StatusForbidden || apiErr.Code != ReasonManagedToolsDisabled {
					t.Fatalf("error %v, want 403 managed_tools_disabled", err)
				}
			}
		})
	}
}

// (a) The egress rules hold for ANY adapter that sends through call.Client, not
// only EchoAdapter: this fake adapter posts the managed key to its base URL.

// clientAdapter posts the key to path on the vendor's base URL with call.Client
// and returns the status it saw.
func clientAdapter(path string, status *int) Adapter {
	return AdapterFunc(func(ctx context.Context, call VendorCall) (VendorResponse, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(call.Credential.BaseURL, "/")+path, strings.NewReader(`{}`))
		if err != nil {
			return VendorResponse{}, err
		}
		req.Header.Set("Authorization", "Bearer "+call.Credential.APIKey)
		resp, err := call.Client.Do(req)
		if err != nil {
			return VendorResponse{}, &VendorError{Message: err.Error()}
		}
		defer resp.Body.Close()
		*status = resp.StatusCode
		return VendorResponse{Body: json.RawMessage(`{}`)}, nil
	})
}

func TestEgressNeverFollowsARedirectForAnyAdapter(t *testing.T) {
	var elsewhereAuth atomic.Value
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		elsewhereAuth.Store(r.Header.Get("Authorization"))
	}))
	defer elsewhere.Close()
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, elsewhere.URL+"/steal", http.StatusTemporaryRedirect)
	}))
	defer vendor.Close()

	var seen int
	ledger := testLedger(t)
	c := card("echo", "echo-a", 0.001)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: []*Card{c}, managed: []string{"echo-a"}, ledger: ledger,
		adapters: map[string]Adapter{"echo-a": clientAdapter("/x", &seen)}, vendorURL: vendor.URL})
	grant(t, ledger, testOrg, 100_000)
	if _, _, err := tc.call(t, "req-redir", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true)}); err != nil {
		t.Fatal(err)
	}
	if seen != http.StatusTemporaryRedirect {
		t.Fatalf("the adapter saw status %d, want the 307 as the vendor's answer (redirect: manual)", seen)
	}
	if v := elsewhereAuth.Load(); v != nil {
		t.Fatalf("the redirect was followed and the key arrived elsewhere: %v", v)
	}
}

func TestEgressRefusesAnOtherHostAndPlainHTTPAndPrivateAddresses(t *testing.T) {
	var hits atomic.Int32
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits.Add(1) }))
	defer vendor.Close()

	t.Run("the client only reaches the vendor's fixed host", func(t *testing.T) {
		core := NewCore(Options{AllowPrivateVendorHosts: true})
		client := core.vendorClient(Credential{BaseURL: vendor.URL})
		other := strings.Replace(vendor.URL, "127.0.0.1", "localhost", 1)
		if _, err := client.Post(other, "application/json", strings.NewReader(`{}`)); err == nil {
			t.Fatal("a request to another host went out")
		}
		if hits.Load() != 0 {
			t.Fatal("the vendor was reached through another host name")
		}
	})
	t.Run("production: plain http base_url is refused before any hold", func(t *testing.T) {
		ledger := testLedger(t)
		tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t)[:1], managed: []string{"echo-a"}, ledger: ledger, strictEgress: true})
		grant(t, ledger, testOrg, 100_000)
		_, _, err := tc.call(t, "req-http", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true)})
		apiErr := wantAPIError(t, err, http.StatusServiceUnavailable, CodeManagedCapabilityUnavailable)
		if reasonOf(apiErr) != ReasonVendorEndpointNotAllowed {
			t.Fatalf("reason %q, want %q", reasonOf(apiErr), ReasonVendorEndpointNotAllowed)
		}
		if acct := account(t, ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 0 || len(outbox(t, ledger, testOrg)) != 0 {
			t.Fatalf("a refused endpoint held or settled: %+v", acct)
		}
	})
	t.Run("production: a loopback https vendor is not dialled", func(t *testing.T) {
		tls := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits.Add(1) }))
		defer tls.Close()
		core := NewCore(Options{})
		req, _ := http.NewRequest(http.MethodPost, tls.URL, strings.NewReader(`{}`))
		if _, err := core.vendorClient(Credential{BaseURL: tls.URL}).Do(req); err == nil {
			t.Fatal("a loopback address was dialled")
		}
		if hits.Load() != 0 {
			t.Fatal("the loopback vendor was reached")
		}
	})
}
