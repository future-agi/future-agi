package anthropic

import (
	"slices"
	"testing"
)

func TestExamplesOfAToolAreNamed(t *testing.T) {
	for tool, named := range map[string]bool{
		`{"name":"f","input_schema":{"type":"object"},"input_examples":[{"city":"Paris"}]}`:              true,
		`{"name":"f","input_schema":{"type":"object"},"input_examples":[]}`:                              false,
		`{"name":"f","input_schema":{"type":"object","properties":{"input_examples":{"type":"array"}}}}`: false,
		`{"name":"f","input_schema":{"type":"object"}}`:                                                  false,
	} {
		_, drops, err := New().RequestToCanonical([]byte(`{"model":"m","max_tokens":9,"tools":[{"name":"g","input_schema":{"type":"object"}},` + tool + `],"messages":[{"role":"user","content":"hi"}]}`))
		if err != nil {
			t.Fatal(err)
		}
		if slices.Contains(drops, "input_examples_unsupported") != named {
			t.Errorf("%s: named %v", tool, drops)
		}
	}
}
