package anthropic

import (
	"slices"
	"testing"
)

// output_config.effort stays with the request. Gemini 4 has a way of its own for it, and a
// thinking budget says no level. A client that switches thinking off does not want another
// model to think.
func TestTheEffortStaysWithTheRequest(t *testing.T) {
	for _, tc := range []struct {
		model, more, want, extra string
		named                    bool
	}{
		{"gpt-5.2", `,"output_config":{"effort":"xhigh"}`, "xhigh", "", false},
		{"gpt-5.2", `,"output_config":{"effort":" High "}`, "high", "", false},
		{"gpt-5.2", `,"output_config":{"effort":"made up"}`, "", "", true},
		{"gpt-5.2", `,"thinking":{"type":"enabled","budget_tokens":20000}`, "", "", false},
		{"gpt-5.2", ``, "", "", false},
		{"gpt-5.2", `,"output_config":{"effort":"high"},"thinking":{"type":"adaptive"}`, "high", "", false},
		{"gpt-5.2", `,"output_config":{"effort":"high"},"thinking":{"type":"disabled"}`, "", "", true},
		{"gemini-4-hydrogen", `,"output_config":{"effort":"low"}`, "", `"low"`, false},
	} {
		body := []byte(`{"model":"` + tc.model + `","max_tokens":9,"messages":[{"role":"user","content":"hi"}]` + tc.more + `}`)
		req, drops, err := New().RequestToCanonical(body)
		if err != nil {
			t.Fatal(err)
		}
		for range 2 { // as translated, and after the model is known
			if req.Effort != tc.want || string(req.Extra["reasoning_effort"]) != tc.extra {
				t.Errorf("%s%s: %q and %s, want %q and %s", tc.model, tc.more, req.Effort, req.Extra["reasoning_effort"], tc.want, tc.extra)
			}
			if named := slices.Contains(drops, "effort_unsupported"); named != tc.named {
				t.Errorf("%s%s: named %q", tc.model, tc.more, drops)
			}
			drops = ApplyGemini4Thinking(body, tc.model, req, drops)
		}
	}
}
