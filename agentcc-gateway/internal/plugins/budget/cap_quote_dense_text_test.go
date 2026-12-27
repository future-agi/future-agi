package budget

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestQualifyCapChatUsesDenseTextUpperBoundForPromptTokens(t *testing.T) {
	// Dense numeric/hex payload: 4000 bytes can tokenize near 4000 tokens,
	// whereas the 4-byte heuristic estimates ~1000 tokens.
	dense := strings.Repeat("9f8e7d6c5b4a3210", 250)
	rawContent, err := json.Marshal(dense)
	if err != nil {
		t.Fatal(err)
	}
	outCap := 10
	req := &models.ChatCompletionRequest{
		Model:     "dense-model",
		MaxTokens: &outCap,
		Messages:  []models.Message{{Role: "user", Content: rawContent}},
	}
	// $10 per 1M prompt tokens -> $0.00001 per prompt token (10 micros/token).
	card := models.PriceCard{
		Prompt:     10.0 / 1_000_000.0,
		Completion: 0,
		Source:     models.PriceSourceCatalog,
	}
	limit := 1.0
	policy := &tenant.OrgConfig{
		Meta: &tenant.ConfigMeta{Version: 1},
		Budgets: &tenant.BudgetsConfig{
			Enabled:              true,
			AdmissionCapsEnabled: true,
			PolicyRevision:       1,
			NoMaxTokens:          "clamp",
			KeyIDs: map[string]*tenant.AdmissionCapConfig{
				"k1": {Limit: &limit, Period: "daily", ActivatedAt: "2026-10-27T00:00:00Z"},
			},
		},
	}
	a, refusal := ResolveAdmission(auth.Identity{OrgID: "org-dense", KeyID: "k1"}, policy, time.Now().Add(time.Minute))
	if refusal != nil || a == nil {
		t.Fatalf("resolve admission: admission=%v refusal=%v", a, refusal)
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Provider, rc.Model, rc.EndpointType = "synthetic", "dense-model", "chat"
	rc.Metadata["org_id"], rc.Metadata["auth_key_id"] = "org-dense", "k1"
	rc.Request = req
	rc.Billing.EndpointSet = []models.EndpointRef{{Price: card}}
	BindAdmission(rc, a)

	if err := QualifyCapChat(rc, nil, 0, 256); err != nil {
		t.Fatalf("QualifyCapChat: %v", err)
	}

	_, heuristicMicros, ok := billing.HighestCard(rc.Billing.EndpointSet, req, 0, 256)
	if !ok {
		t.Fatal("billing.HighestCard returned ok=false")
	}
	minExpected := int64(len(dense)) * 10
	if a.quoteMicros < minExpected {
		t.Fatalf("strict quoteMicros = %d, want >= %d (heuristic=%d)", a.quoteMicros, minExpected, heuristicMicros)
	}
	if a.quoteMicros <= heuristicMicros {
		t.Fatalf("strict quoteMicros = %d should exceed 4-byte heuristic %d for dense text", a.quoteMicros, heuristicMicros)
	}
}
