package main

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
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
