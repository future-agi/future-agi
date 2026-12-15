package logging

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A request priced from the model database reaches Django with cost_source
// "catalogue", the value production returns and the request log, its API and
// its export carry. Its attempts keep the precise source, modeldb.
func TestCatalogueSourceLabelInLogEntryV2(t *testing.T) {
	rec := TraceRecord{RequestID: "req_catalogue", Timestamp: time.Unix(1700000000, 0).UTC(), Model: "gpt-4o",
		Provider: "openai", PromptTokens: 1000, CompletionTokens: 500, TotalTokens: 1500, StatusCode: 200,
		Metadata: map[string]string{"cost": "0.007500"}}
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.RequestID = rec.RequestID
	rc.Model = rec.Model
	rc.Provider = rec.Provider
	rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "openai", Model: "gpt-4o",
		CredentialType: models.CredentialBYOK, StatusCode: 200, Outcome: models.OutcomeSuccess,
		StartedAt: rec.Timestamp, PromptTokens: 1000, CompletionTokens: 500,
		UpstreamCostMicros: 7500, BilledCostMicros: 7500, CostSource: models.CostSourceModelDB, Billable: true})
	rc.Billing = models.BillingState{Mode: models.BillingModeBYOK, CredentialType: models.CredentialBYOK,
		UpstreamMicros: 7500, CostSource: models.CostSourceModelDB}

	st := rc.SnapshotV2()
	e := toJSONMap(t, buildLogEntry(rec, &st, nil, DefaultLogEntryOptions()))
	if errs := schematest.Validate(t, "log-entry-v2.schema.json", e); len(errs) > 0 {
		t.Errorf("the entry fails log-entry-v2.schema.json: %v", errs)
	}
	if e["cost_source"] != "catalogue" {
		t.Errorf("cost_source = %v, want catalogue", e["cost_source"])
	}
	attempts, _ := e["attempts"].([]any)
	if len(attempts) != 1 {
		t.Fatalf("attempts = %v, want one", e["attempts"])
	}
	if a, _ := attempts[0].(map[string]any); a["cost_source"] != "modeldb" {
		t.Errorf("attempts[0].cost_source = %v, want modeldb", a["cost_source"])
	}
}
