package budget

import (
	"context"
	"encoding/json"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func newKeyBudgetTestPlugin(t *testing.T, orgID, keyName, keyID, keyPrefix string, limit float64) *Plugin {
	t.Helper()
	store := tenant.NewStore()
	hard := true
	store.Set(orgID, &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				keyName: {
					Limit:  limit,
					Period: "monthly",
					Hard:   &hard,
				},
			},
		},
	})
	pricing := NewPricingLookup(map[string]config.CustomPricing{
		"test-model": {
			InputPerMTok:  1000.0,
			OutputPerMTok: 10000.0,
		},
	})
	return New(nil, pricing, true, store)
}

func makeKeyBudgetRequest(orgID, keyName, keyID, keyPrefix string, maxTokens int) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.Model = "test-model"
	rc.Metadata[tenant.MetadataKeyOrgID] = orgID
	if keyName != "" {
		rc.Metadata["auth_key_name"] = keyName
	}
	if keyID != "" {
		rc.Metadata["auth_key_id"] = keyID
	}
	if keyPrefix != "" {
		rc.Metadata["auth_key_prefix"] = keyPrefix
	}
	mt := maxTokens
	rc.Request = &models.ChatCompletionRequest{
		Model:     "test-model",
		MaxTokens: &mt,
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"hello world"`)},
		},
	}
	return rc
}

func TestKeyBudgetConcurrentBurstEnforcesHardLimit(t *testing.T) {
	// Each request with max_tokens=100 at $10,000/MTok output holds ~$1.00.
	// With a $2.50 hard key limit, at most 2 concurrent in-flight requests may pass.
	p := newKeyBudgetTestPlugin(t, "org-conc", "burst-key", "key-id-1", "fi_burst", 2.50)

	const workers = 16
	start := make(chan struct{})
	var admitted atomic.Int32
	var rejected atomic.Int32
	var wg sync.WaitGroup
	admittedRCs := make(chan *models.RequestContext, workers)

	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			rc := makeKeyBudgetRequest("org-conc", "burst-key", "key-id-1", "fi_burst", 100)
			<-start
			res := p.ProcessRequest(context.Background(), rc)
			if res.Action == pipeline.Continue {
				admitted.Add(1)
				admittedRCs <- rc
			} else {
				rejected.Add(1)
				rc.Release()
			}
		}()
	}

	close(start)
	wg.Wait()
	close(admittedRCs)

	if got := admitted.Load(); got != 2 {
		t.Fatalf("expected exactly 2 concurrent requests admitted under $2.50 limit (~$1.00 hold each), got %d (rejected=%d)", got, rejected.Load())
	}
	if got := rejected.Load(); got != workers-2 {
		t.Fatalf("expected %d rejected requests, got %d", workers-2, got)
	}

	// Complete the 2 admitted requests with zero actual spend; holds must release so a new request can pass.
	for rc := range admittedRCs {
		p.ProcessResponse(context.Background(), rc)
		rc.Release()
	}

	rcAfter := makeKeyBudgetRequest("org-conc", "burst-key", "key-id-1", "fi_burst", 100)
	defer rcAfter.Release()
	if res := p.ProcessRequest(context.Background(), rcAfter); res.Action != pipeline.Continue {
		t.Fatalf("expected request after hold release to be admitted, got %+v", res)
	}
	p.ProcessResponse(context.Background(), rcAfter)
}

func TestKeyBudgetMatchesByKeyIDAndPrefix(t *testing.T) {
	for _, tc := range []struct {
		name      string
		budgetKey string
		keyName   string
		keyID     string
		keyPrefix string
	}{
		{"by_key_id", "gw-key-42", "friendly-name", "gw-key-42", "fi_abc123"},
		{"by_key_prefix", "fi_abc123", "friendly-name", "gw-key-42", "fi_abc123"},
		{"by_key_name", "friendly-name", "friendly-name", "gw-key-42", "fi_abc123"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := newKeyBudgetTestPlugin(t, "org-id-match", tc.budgetKey, tc.keyID, tc.keyPrefix, 1.50)

			rc1 := makeKeyBudgetRequest("org-id-match", tc.keyName, tc.keyID, tc.keyPrefix, 100)
			defer rc1.Release()
			if res := p.ProcessRequest(context.Background(), rc1); res.Action != pipeline.Continue {
				t.Fatalf("first request should be admitted: %+v", res)
			}

			// While rc1 is still in flight (~$1.00 held), a second ~$1.00 request must be blocked under $1.50 limit.
			rc2 := makeKeyBudgetRequest("org-id-match", tc.keyName, tc.keyID, tc.keyPrefix, 100)
			defer rc2.Release()
			if res := p.ProcessRequest(context.Background(), rc2); res.Action == pipeline.Continue || res.Error == nil || res.Error.Status != 429 {
				t.Fatalf("second concurrent request should be rejected with 429 under %s limit, got %+v", tc.name, res)
			}

			p.ProcessResponse(context.Background(), rc1)
		})
	}
}

func TestOrgHoldRollbackOnSecondLevelRejection(t *testing.T) {
	store := tenant.NewStore()
	hard := true
	store.Set("org-rollback", &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			OrgLimit:      5.00,
			HardLimit:     true,
			DefaultPeriod: "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				"tight-key": {Limit: 0.50, Period: "monthly", Hard: &hard},
			},
		},
	})
	pricing := NewPricingLookup(map[string]config.CustomPricing{
		"test-model": {InputPerMTok: 1000.0, OutputPerMTok: 10000.0},
	})
	p := New(nil, pricing, true, store)

	// Hold is ~$1.00: fits org ($5.00), exceeds key ($0.50). Org hold must be rolled back.
	rc := makeKeyBudgetRequest("org-rollback", "tight-key", "", "", 100)
	defer rc.Release()
	res := p.ProcessRequest(context.Background(), rc)
	if res.Action == pipeline.Continue || res.Error == nil || res.Error.Status != 429 {
		t.Fatalf("expected 429 rejection by tight key budget, got %+v", res)
	}

	hc := p.getOrgHierarchy("org-rollback")
	bc := hc.getOrCreateCounter("org", "")
	bc.mu.Lock()
	held := bc.heldSpend
	bc.mu.Unlock()
	if held != 0 {
		t.Fatalf("expected org hold to be rolled back to 0 after key-level rejection, got %s", fmt.Sprintf("%.4f", held))
	}
}
