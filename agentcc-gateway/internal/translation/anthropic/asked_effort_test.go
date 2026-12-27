package anthropic

import "testing"

// output_config.effort stays with the request. Gemini 4 has a way of its own for it, and a
// thinking budget says no level.
func TestTheEffortStaysWithTheRequest(t *testing.T) {
	for _, tc := range []struct{ model, more, want, extra string }{
		{"gpt-5.2", `,"output_config":{"effort":"xhigh"}`, "xhigh", ""},
		{"gpt-5.2", `,"output_config":{"effort":" High "}`, "high", ""},
		{"gpt-5.2", `,"output_config":{"effort":"made up"}`, "", ""},
		{"gpt-5.2", `,"thinking":{"type":"enabled","budget_tokens":20000}`, "", ""},
		{"gpt-5.2", ``, "", ""},
		{"gemini-4-hydrogen", `,"output_config":{"effort":"low"}`, "", `"low"`},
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
			drops = ApplyGemini4Thinking(body, tc.model, req, drops)
		}
	}
}
