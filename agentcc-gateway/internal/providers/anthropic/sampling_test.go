package anthropic

import (
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Newer Claude models answer 400 to temperature and top_p, and some of them to a forced
// tool. The two lists differ.
func TestSettingsThatNewerClaudeModelsRefuse(t *testing.T) {
	for model, takes := range map[string]struct{ sampling, forced bool }{
		"claude-opus-4-6":                    {true, true},
		"claude-sonnet-4-5-20250929":         {true, true},
		"claude-haiku-4-5":                   {true, true},
		"claude-3-5-sonnet-20241022":         {true, true},
		"claude-opus-4-7":                    {false, true},
		"claude-opus-4-8":                    {false, true},
		"claude-opus-5":                      {false, true},
		"claude-sonnet-5":                    {false, true},
		"claude-fable-5":                     {false, true},
		"claude-haiku-5-5":                   {false, true},
		"claude-opus-5-5":                    {false, false},
		"anthropic/claude-opus-5.6":          {false, false},
		"claude-sonnet-5-5":                  {false, false},
		"claude-sonnet-5-6":                  {false, false},
		"claude-fable-5-1":                   {false, false},
		"claude-fable-5-2":                   {false, false},
		"claude-mythos-5-2":                  {false, false},
		"some-model-behind-the-messages-api": {true, true},
	} {
		request := func() *models.ChatCompletionRequest {
			temperature, topP := 0.2, 0.9
			return &models.ChatCompletionRequest{
				Model: model, Temperature: &temperature, TopP: &topP,
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				Tools:    []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}},
			}
		}
		req := request()
		ar, err := translateRequest(req)
		if err != nil {
			t.Fatal(err)
		}
		if (ar.Temperature != nil) != takes.sampling || (ar.TopP != nil) != takes.sampling {
			t.Errorf("%s: temperature %v and top_p %v are sent, want %v", model, ar.Temperature, ar.TopP, takes.sampling)
		}
		_, drops := (&Provider{}).ChatRouteDrops(req)
		if slices.Contains(drops, "temperature") == takes.sampling || slices.Contains(drops, "top_p") == takes.sampling {
			t.Errorf("%s: drops %v", model, drops)
		}
		one := 1.0
		req.Temperature, req.TopP = &one, nil
		if _, drops := (&Provider{}).ChatRouteDrops(req); len(drops) != 0 {
			t.Errorf("%s: the default temperature is reported: %v", model, drops)
		}

		for _, choice := range []string{`"required"`, `{"type":"function","function":{"name":"f"}}`, `{"type":"any"}`, `{"type":"tool","name":"f"}`,
			`{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"f"}}]}}`} {
			req := request()
			req.ToolChoice = json.RawMessage(choice)
			_, err := translateRequest(req)
			var refusal *models.APIError
			if takes.forced && err != nil || !takes.forced && (!errors.As(err, &refusal) || refusal.Status != http.StatusBadRequest || refusal.Code != "unsupported_tool_choice") {
				t.Errorf("%s with tool_choice %s: %v, want it taken: %v", model, choice, err, takes.forced)
			}
		}
		for _, choice := range []string{`"auto"`, `"none"`, `{"type":"auto","disable_parallel_tool_use":true}`} {
			req := request()
			req.ToolChoice = json.RawMessage(choice)
			if _, err := translateRequest(req); err != nil {
				t.Errorf("%s with tool_choice %s: %v", model, choice, err)
			}
		}
	}
}
