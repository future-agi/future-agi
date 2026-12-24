package main

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

// A provider entry that has no maximum does not hide the model's own.
func TestMaxOutputOfFallsBackToThePlainModel(t *testing.T) {
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		"openrouter/acme/a": {ID: "openrouter/acme/a"},
		"acme/a":            {ID: "acme/a", MaxOutputTokens: 8_192},
		"openrouter/acme/b": {ID: "openrouter/acme/b", MaxOutputTokens: 4_000},
		"acme/b":            {ID: "acme/b", MaxOutputTokens: 9_000},
	}, nil)
	for model, want := range map[string]int{"acme/a": 8_192, "acme/b": 4_000, "acme/none": 0} {
		if got := maxOutputOf(db, "openrouter", model); got != want {
			t.Errorf("%s: %d, want %d", model, got, want)
		}
	}
	if got := maxOutputOf(nil, "openrouter", "acme/a"); got != 0 {
		t.Errorf("no model database: %d, want 0", got)
	}
}

// An openai_compatible source publishes no maximum. A model that the bundled
// database knows takes its number from there; any other stays unknown.
func TestMaxOutputOfAnOpenAICompatibleSource(t *testing.T) {
	listed := map[string]*catalog.Model{}
	for _, id := range []string{"gpt-4o", "acme-new"} {
		listed[id] = &catalog.Model{ID: id, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}
	}
	store := catalog.NewStore()
	store.Put(&catalog.Snapshot{ProviderID: "acme", CatalogSource: catalog.SourceOpenAICompatible, FetchedAt: time.Now(), Models: listed})
	db := server.BuildModelDB(nil, store)
	for model, want := range map[string]int{"gpt-4o": 16_384, "acme-new": 0} {
		if got := maxOutputOf(db, "acme", model); got != want {
			t.Errorf("%s: %d, want %d", model, got, want)
		}
	}
}
