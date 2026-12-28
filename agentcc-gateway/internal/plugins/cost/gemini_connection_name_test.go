package cost

import (
	"context"
	"strconv"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

// "google/gemini-2.5-pro" is what both Google's Gemini API and Vertex AI call
// the model. A connection is charged by where its calls go, whatever its id:
// 100,000 input and 1,000 output tokens.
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
	for provider, want := range map[string]float64{
		"google": gemini, "gemini": gemini, "my-gemini": gemini,
		"vertex": vertex, "vertex_ai": vertex, "vertex_ai_global": vertex, "my-vertex": vertex,
	} {
		for _, model := range []string{"google/gemini-2.5-pro", "gemini-2.5-pro"} {
			rc := flashRC(provider, model, time.Date(2027, 2, 2, 0, 0, 0, 0, time.UTC))
			rc.Response.Usage.PromptTokens, rc.Response.Usage.CompletionTokens = 100_000, 1_000
			rc.Response.Usage.TotalTokens = 101_000
			p.ProcessResponse(context.Background(), rc)
			got, err := strconv.ParseFloat(rc.Metadata["cost"], 64)
			if err != nil || got != want {
				t.Errorf("%s on %q: cost %q (%s), want %v", model, provider, rc.Metadata["cost"], rc.Metadata["cost_source"], want)
			}
		}
	}
}
