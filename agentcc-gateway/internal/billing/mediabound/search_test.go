package mediabound

import (
	"encoding/json"
	"maps"
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
)

// A sonar model with a price for a search in one of the two bundled lists must get a
// line here, or its search is not held.
func TestEverySonarModelHasItsSearches(t *testing.T) {
	bundled, _, err := catalog.BundledOpenRouter()
	if err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile("../../modeldb/litellm.json")
	if err != nil {
		t.Fatal(err)
	}
	var entries map[string]json.RawMessage
	if err := json.Unmarshal(raw, &entries); err != nil {
		t.Fatal(err)
	}
	dearest := map[string]float64{}
	for id, m := range bundled {
		if strings.HasPrefix(id, "perplexity/") {
			dearest[id] = m.Prices.WebSearch
		}
	}
	for id, entry := range entries {
		if !strings.HasPrefix(id, "perplexity/") {
			continue
		}
		var prices struct {
			Search map[string]float64 `json:"search_context_cost_per_query"`
		}
		if err := json.Unmarshal(entry, &prices); err != nil {
			t.Fatal(err)
		}
		for _, usd := range prices.Search {
			dearest[id] = max(dearest[id], usd)
		}
	}
	for id, usd := range dearest {
		if got := SearchOf(id); got.Requests == 0 || usd <= 0 || got.ListedUSD != usd {
			t.Errorf("%s: %+v, but a search is listed at $%v", id, got, usd)
		}
	}
	if len(dearest) != len(searches) {
		t.Errorf("the lists have %v, the table %d models", slices.Sorted(maps.Keys(dearest)), len(searches))
	}
}

func TestSearchGoesByTheExactName(t *testing.T) {
	sonar := Search{Requests: 1, ListedUSD: 0.012}
	deep := Search{Requests: 50, Guessed: true, WholeContext: true, ListedUSD: 0.005}
	for id, want := range map[string]Search{
		"perplexity/sonar":                          sonar,
		"perplexity/sonar:nitro":                    sonar,
		"perplexity/sonar-2026-10-15":               sonar,
		"perplexity/sonar-deep-research":            deep,
		"perplexity/sonar-deep-research-2026-10-15": deep,
		"perplexity/sonar-next":                     {},
		"sonar":                                     {},
		"openai/gpt-5.5":                            {},
	} {
		if got := SearchOf(id); got != want {
			t.Errorf("%s: %+v, want %+v", id, got, want)
		}
	}
}
