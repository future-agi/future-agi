package server

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func newAccountPoolQuotaHandlers(t *testing.T) (*Handlers, *accountpool.Manager, *accountpool.Account) {
	t.Helper()
	vault, err := accountpool.NewVault("0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := accountpool.NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := accountpool.NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	acct := &accountpool.Account{ID: "acct-genai", WorkspaceID: "ws-1", Provider: "google", DailyTokenCap: 1000, MonthlyUSDCap: 10}
	return &Handlers{accountPoolMgr: mgr}, mgr, acct
}

func pooledRC(acctID, reservationID string) *models.RequestContext {
	return &models.RequestContext{Metadata: map[string]string{
		"account_pool_id":           acctID,
		"account_pool_workspace_id": "ws-1",
		accountPoolReservationKey:   reservationID,
	}}
}

// The GenAI handler (stream and non-stream) reports every pooled outcome through
// recordAccountPoolOutcome; this pins that a success records usage and settles the reservation.
func TestAccountPoolQuota_PooledSuccessRecordsUsageAndSettlesReservation(t *testing.T) {
	h, mgr, acct := newAccountPoolQuotaHandlers(t)
	id, ok := mgr.Quota().Reserve(acct, 900, 0)
	if !ok || id == "" {
		t.Fatalf("reserve: ok=%v id=%q", ok, id)
	}
	rc := pooledRC(acct.ID, id)
	rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 40, CompletionTokens: 60, TotalTokens: 100}}
	h.recordAccountPoolOutcome(rc, nil)

	if got := mgr.Quota().Snapshot(acct).DailyTokensUsed; got != 100 {
		t.Fatalf("daily_tokens_used = %d, want 100", got)
	}
	if mgr.Quota().ReservationAccount(id) != "" {
		t.Fatalf("the reservation must be settled (dropped) after the outcome is recorded")
	}
	if _, present := rc.Metadata[accountPoolReservationKey]; present {
		t.Fatalf("reservation id must be cleared from the request metadata")
	}
	// 900 reserved tokens were freed: a large request fits again.
	if _, ok := mgr.Quota().Reserve(acct, 800, 0); !ok {
		t.Fatalf("settled reservation must free the headroom it held")
	}
}

func TestAccountPoolQuota_PooledUpstream429ReleasesReservationAndCoolsAccount(t *testing.T) {
	h, mgr, acct := newAccountPoolQuotaHandlers(t)
	id, ok := mgr.Quota().Reserve(acct, 1000, 0)
	if !ok {
		t.Fatalf("reserve should be admitted")
	}
	rc := pooledRC(acct.ID, id)
	h.recordAccountPoolOutcome(rc, &models.APIError{Status: http.StatusTooManyRequests, UpstreamStatus: http.StatusTooManyRequests, RetryAfterSec: 30})

	if !mgr.Quota().IsCooling(acct.ID) {
		t.Fatalf("an upstream 429 must put the account in cooldown")
	}
	if mgr.Quota().ReservationAccount(id) != "" {
		t.Fatalf("a failed request must release its reservation")
	}
	if got := mgr.Quota().Snapshot(acct).DailyTokensUsed; got != 0 {
		t.Fatalf("a failed request must not record usage, got %d", got)
	}
}

func TestAccountPoolQuota_ReservationEstimateFromRequest(t *testing.T) {
	h := &Handlers{}
	maxTokens := 256
	rc := &models.RequestContext{Request: &models.ChatCompletionRequest{MaxTokens: &maxTokens}}
	tokens, _ := h.estimateAccountPoolReservation(rc, "gemini-2.5-flash")
	if tokens < int64(maxTokens) {
		t.Fatalf("estimate %d must include max_tokens %d", tokens, maxTokens)
	}
	if tokens, usd := h.estimateAccountPoolReservation(&models.RequestContext{}, "x"); tokens != 0 || usd != 0 {
		t.Fatalf("no request body means a zero estimate, got %d/%v", tokens, usd)
	}
}
