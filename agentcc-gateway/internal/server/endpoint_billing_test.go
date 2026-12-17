package server

import (
	"math"
	"testing"

	"gopkg.in/yaml.v3"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

// A config override can price every endpoint the cost plugin prices. The
// per-query, per-page, per-image and per-second prices used to be dropped on
// the way from the config file to the model table.
func TestModelOverridesCarryEndpointPrices(t *testing.T) {
	var overrides map[string]config.ModelOverrideConfig
	err := yaml.Unmarshal([]byte(`
rerank-fixture: {pricing: {input_per_query: 0.002}}
ocr-fixture: {pricing: {per_page: 0.001}}
image-fixture: {pricing: {output_per_image: 0.04}}
video-fixture: {pricing: {output_per_second: 0.5}}
`), &overrides)
	if err != nil {
		t.Fatal(err)
	}
	db := modeldb.New(nil, ConvertModelOverrides(overrides))

	// The model table's own lookups, for the unit counts the public test
	// prices: 3 queries, 2 pages, 2 images, 4 seconds.
	checks := []struct {
		name string
		cost func() (float64, bool)
		want float64
	}{
		{"per query", func() (float64, bool) {
			p, ok := db.Prices("", "rerank-fixture")
			return p.PerQuery * 3, ok
		}, 0.006},
		{"per page", func() (float64, bool) {
			perPage, _, ok := db.OCRPrices("", "ocr-fixture")
			return perPage * 2, ok
		}, 0.002},
		{"per image", func() (float64, bool) {
			price, ok := db.ImagePrice("image-fixture", "", "")
			return price * 2, ok
		}, 0.08},
		{"per second", func() (float64, bool) {
			p, ok := db.GetPricing("video-fixture")
			if !ok {
				return 0, false
			}
			return p.OutputPerSecond * 4, true
		}, 2},
	}
	for _, c := range checks {
		got, ok := c.cost()
		if !ok || math.Abs(got-c.want) > 1e-9 {
			t.Errorf("%s: cost = %v, %v; want %v", c.name, got, ok, c.want)
		}
	}
}
