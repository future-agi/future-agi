package openai

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Which chat request with a function tool goes to the Responses API, for each model
// family and reasoning effort.
func TestToolRouteOfEachModel(t *testing.T) {
	const chat, responses = false, true
	for _, tc := range []struct {
		models              string
		left, none, another bool // the effort is left out, "none", "low"
	}{
		// Never on chat completions.
		{"gpt-6-astra gpt-6.1-sol gpt-6.1-terra gpt-6.2-sol gpt-6.2-astra gpt-6.3-astra", responses, responses, responses},
		{"gpt-6.2-sol-pro gpt-6.1-terra-2026-10-01 openai/gpt-6.3-astra acme/openai/gpt-6.2-astra GPT-6.1-Sol", responses, responses, responses},
		{"gpt-5.4-pro gpt-5.5-pro gpt-5.5-pro-2026-04-23 openai/gpt-5.4-pro", responses, responses, responses},
		// Not in the table: a GPT-6 or later name goes where OpenAI's guides send tools.
		{"gpt-6 gpt-6-cyber gpt-6.4-sol gpt-6.10 gpt-7 gpt-7-luna-2027-05-01 gpt-10.1-sol", responses, responses, responses},
		// Only with "none".
		{"gpt-5.6 gpt-5.6-terra gpt-6-sol gpt-6-luna gpt-6-sol-pro gpt-6-luna-2026-09-01 openai/gpt-6-sol", responses, chat, responses},
		// Not beside an effort.
		{"gpt-5.4 gpt-5.5 gpt-5.4-mini gpt-5.4-nano-2026-03-17 openai/gpt-5.5", chat, chat, responses},
		// Always.
		{"gpt-5 gpt-5.1 gpt-5.2 gpt-5-mini gpt-5.60 gpt-4.1 gpt-4o gpt-35-turbo gpt-oss-120b openai/gpt-oss-20b gpt-image-2 o3 chat-latest gpt- llama-6 my-gpt-6-sol", chat, chat, chat},
	} {
		for _, model := range strings.Fields(tc.models) {
			for effort, want := range map[string]bool{"": tc.left, `"none"`: tc.none, `"low"`: tc.another} {
				req := toolTurnRequest(model)
				if effort != "" {
					req = withEffort(model, effort)
				}
				if got := NeedsResponses(req); got != want {
					t.Errorf("%s with effort %s: over the Responses API %v, want %v", model, effort, got, want)
				}
				req.Tools = nil
				if NeedsResponses(req) {
					t.Errorf("%s with effort %s and no tools left chat completions", model, effort)
				}
			}
		}
	}
}

// A model that never takes tools on chat completions keeps the caller's effort,
// "none" too, and is not advised to send it.
func TestToolsOnResponsesKeepTheEffort(t *testing.T) {
	out := mustResponsesRequest(t, withEffort("gpt-6.1-terra", `"none"`))
	if out.Reasoning == nil || out.Reasoning.Effort != "none" {
		t.Errorf("reasoning = %+v, want the effort none", out.Reasoning)
	}
	var custom models.Tool
	if err := json.Unmarshal([]byte(`{"type":"custom","custom":{"name":"run_sql"}}`), &custom); err != nil {
		t.Fatal(err)
	}
	for model, want := range map[string]struct {
		reason  string
		advised bool
	}{
		"gpt-6.2-sol": {"a model that takes them only over the Responses API", false},
		"gpt-6-sol":   {"a model that takes them with reasoning only over the Responses API", true},
		"gpt-5.5":     {"a model that takes them beside a reasoning effort only over the Responses API", true},
	} {
		req := withEffort(model, `"low"`)
		req.Tools = append(req.Tools, custom)
		_, err := toResponsesRequest(req, false)
		if err == nil || !strings.Contains(err.Message, want.reason) || strings.Contains(err.Message, `reasoning_effort to "none"`) != want.advised {
			t.Errorf("%s: %v, want the reason %q and the advice to send none: %v", model, err, want.reason, want.advised)
		}
	}
}
