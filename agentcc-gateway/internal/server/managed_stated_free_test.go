package server

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

// A gateway with a managed provider still knows which bundled models are
// free, so an own-key call to one is not taken for a call with no price.
func TestBuildModelDBKeepsStatedFreeModels(t *testing.T) {
	store := catalog.NewStore()
	store.Put(&catalog.Snapshot{ProviderID: "openrouter", Source: catalog.OriginBundled, CatalogSource: catalog.SourceOpenRouter,
		FetchedAt: time.Now(), Models: testCatalogModels})
	rate := 1e-6
	for name, overrides := range map[string]map[string]modeldb.ModelOverride{
		"no overrides": nil,
		"overrides":    {"operator/x": {Pricing: &modeldb.PricingOverride{InputPerToken: &rate}}},
	} {
		if !BuildModelDB(overrides, store).StatedFree("ollama/llama3", "ollama", "") {
			t.Errorf("%s: ollama/llama3 is no longer stated free", name)
		}
	}
}
