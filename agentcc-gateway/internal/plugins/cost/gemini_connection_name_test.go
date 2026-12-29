package cost

import (
	"context"
	"strconv"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// "google/gemini-2.5-pro" is what both Google's Gemini API and Vertex AI call
// the model. A connection is charged by where its calls go, whatever its id, on
// a customer's own key and on a managed one: 100,000 input and 1,000 output
// tokens.
func TestGemini25ProIsChargedByWhereTheConnectionGoes(t *testing.T) {
	const gemini, vertex = 0.1575, 0.135
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	p.SetPriceTables(func(_, providerID string) string {
		switch providerID {
		case "google", "gemini", "my-gemini":
			return "gemini"
		default:
			return "vertex_ai"
		}
	})
	both := []string{"gemini-2.5-pro", "google/gemini-2.5-pro"}
	for _, c := range []struct {
		provider string
		managed  bool
		models   []string
		want     float64
	}{
		{"google", false, both, gemini},
		{"gemini", false, both, gemini},
		{"my-gemini", false, both, gemini},
		{"vertex", false, both, vertex},
		{"vertex_ai", false, both, vertex},
		{"vertex_ai_global", false, both, vertex},
		{"my-vertex", false, both, vertex},
		{"google", true, both, gemini},
		{"gemini", true, both, gemini},
		{"vertex", true, both[:1], vertex},
		{"vertex_ai", true, both[:1], vertex},
		{"vertex_ai_global", true, both, vertex},
		{"my-vertex", true, both, vertex},
	} {
		for _, model := range c.models {
			rc := flashRC(c.provider, model, time.Date(2027, 2, 2, 0, 0, 0, 0, time.UTC))
			rc.Response.Usage.PromptTokens, rc.Response.Usage.CompletionTokens = 100_000, 1_000
			rc.Response.Usage.TotalTokens = 101_000
			if c.managed {
				addAttempt(rc, models.Attempt{Provider: c.provider, Model: model, CredentialType: models.CredentialManaged, Kind: models.AttemptPrimary, Outcome: models.OutcomeSuccess, PromptTokens: 100_000, CompletionTokens: 1_000})
			}
			p.ProcessResponse(context.Background(), rc)
			got, err := strconv.ParseFloat(rc.Metadata["cost"], 64)
			if err != nil || got != c.want {
				t.Errorf("%s on %q (managed %v): cost %q (%s), want %v", model, c.provider, c.managed, rc.Metadata["cost"], rc.Metadata["cost_source"], c.want)
			}
		}
	}
}

// A Vertex AI connection pays Vertex's price also where its id is the Gemini
// API's.
func TestGemini25ProOnAVertexConnectionWithAGeminiAPIID(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	p.SetPriceTables(func(_, _ string) string { return "vertex_ai" })
	for _, c := range []struct{ provider, model string }{
		{"google", "gemini-2.5-pro"},
		{"google", "google/gemini-2.5-pro"},
		{"gemini", "google/gemini-2.5-pro"},
		{"gemini", "gemini-2.5-pro"},
	} {
		for _, managed := range []bool{false, true} {
			rc := flashRC(c.provider, c.model, time.Date(2027, 2, 2, 0, 0, 0, 0, time.UTC))
			rc.Response.Usage.PromptTokens, rc.Response.Usage.CompletionTokens = 100_000, 1_000
			rc.Response.Usage.TotalTokens = 101_000
			if managed {
				addAttempt(rc, models.Attempt{Provider: c.provider, Model: c.model, CredentialType: models.CredentialManaged, Kind: models.AttemptPrimary, Outcome: models.OutcomeSuccess, PromptTokens: 100_000, CompletionTokens: 1_000})
			}
			p.ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != "0.135000" {
				t.Errorf("%s on %q (managed %v): cost %q (%s), want 0.135000", c.model, c.provider, managed, rc.Metadata["cost"], rc.Metadata["cost_source"])
			}
		}
	}
}
