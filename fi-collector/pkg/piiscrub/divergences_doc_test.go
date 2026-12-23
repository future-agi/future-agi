package piiscrub

import (
	"os"
	"strings"
	"testing"
)

func TestGoldenDivergenceReasonsDocumented(t *testing.T) {
	data, err := os.ReadFile("DIVERGENCES.md")
	if err != nil {
		t.Fatal("cannot read DIVERGENCES.md")
	}
	doc := string(data)
	check := func(id, reason string) {
		t.Helper()
		if reason == "" || !strings.Contains(doc, reason) {
			t.Errorf("fixture %s needs a verbatim reason in DIVERGENCES.md", id)
		}
		if !strings.Contains(doc, id) {
			t.Errorf("fixture %s must be listed in DIVERGENCES.md", id)
		}
	}
	for id, e := range goldenExtraPhones {
		check(id, e.reason)
	}
	for id, e := range goldenParityExtraPhones {
		check(id, e.reason)
	}
	for id, e := range layerExceptions {
		check(id, e.reason)
	}
}
