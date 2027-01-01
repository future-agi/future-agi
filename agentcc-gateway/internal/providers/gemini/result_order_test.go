package gemini

import (
	"encoding/json"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Gemini gets the results of a turn in the order of its calls, whatever order they came
// in, and each with the name of its call.
func TestResultsGoOutInTheOrderOfTheirCalls(t *testing.T) {
	for name, tc := range map[string]struct {
		turns []string // "id=function" is a call, "<id" or "<id=function" a result
		want  string
	}{
		"in another order":                        {[]string{"a=f b=f", "<b <a"}, "f:a f:b"},
		"in the same order":                       {[]string{"a=f b=f", "<a <b"}, "f:a f:b"},
		"three calls of two functions":            {[]string{"a=f b=g c=f", "<c <b <a"}, "f:a g:b f:c"},
		"one result is missing":                   {[]string{"a=f b=f c=f", "<c <a"}, "f:a f:c"},
		"a result of no call keeps its place":     {[]string{"a=f b=f", "<b <x <a"}, "f:a x:x f:b"},
		"one id for two calls":                    {[]string{"a=f a=f", "<a <a"}, "f:a f:a"},
		"one id for two functions":                {[]string{"a=f a=g", "<a <a"}, "f:a g:a"},
		"one id, and the caller names them":       {[]string{"a=f a=g b=f", "<b <a=g <a=f"}, "f:a=f g:a=g f:b"},
		"one id, and the caller names one":        {[]string{"a=f a=g", "<a=f <a"}, "f:a=f g:a"},
		"one id, and only the later one is named": {[]string{"a=f a=g", "<a <a=f"}, "f:a=f g:a"},
		"the caller names another function":       {[]string{"a=f b=g", "<b=result <a=result"}, "f:a=result g:b=result"},
		"one of them is named as another":         {[]string{"a=f a=g", "<a=result <a=f"}, "f:a=f g:a=result"},
		"an id again in a later turn":             {[]string{"a=f b=f", "<b <a", "a=g b=g", "<b <a"}, "f:a f:b g:a g:b"},
		"an id again, for another function":       {[]string{"a=f", "<a", "a=g", "<a"}, "f:a g:a"},
		"a single call":                           {[]string{"a=f", "<a"}, "f:a"},
	} {
		req := &models.ChatCompletionRequest{Model: "gemini-3.5-pro", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
		for _, turn := range tc.turns {
			if strings.HasPrefix(turn, "<") {
				for _, result := range strings.Fields(turn) {
					id, function, _ := strings.Cut(result[1:], "=")
					req.Messages = append(req.Messages, models.Message{Role: "tool", ToolCallID: id, Name: function, Content: json.RawMessage(`"` + result[1:] + `"`)})
				}
				continue
			}
			msg := models.Message{Role: "assistant"}
			for _, call := range strings.Fields(turn) {
				id, function, _ := strings.Cut(call, "=")
				msg.ToolCalls = append(msg.ToolCalls, models.ToolCall{ID: id, Type: "function", Function: models.FunctionCall{Name: function, Arguments: "{}"}})
			}
			req.Messages = append(req.Messages, msg)
		}
		sent, _, _ := translateRequest(req)
		var got []string
		for _, content := range sent.Contents {
			for _, part := range content.Parts {
				if r := part.FunctionResponse; r != nil {
					got = append(got, r.Name+":"+strings.Trim(strings.TrimPrefix(string(r.Response), `{"result":`), `"}`))
				}
			}
		}
		if text := strings.Join(got, " "); text != tc.want {
			t.Errorf("%s: %s, want %s", name, text, tc.want)
		}
		if raw, err := json.Marshal(sent); err != nil || strings.Contains(string(raw), `"id"`) {
			t.Errorf("%s: %v, an id goes out: %s", name, err, raw)
		}
	}
}

// Each result costs the same, however many calls the turn has.
func TestOrderingManyResultsTakesNoLongerPerResult(t *testing.T) {
	const n = 200_000
	for name, id := range map[string]func(int) string{"one id": func(int) string { return "a" }, "ids of their own": strconv.Itoa} {
		calls, results := make([]geminiPart, n), make([]geminiPart, n)
		for i := range n {
			calls[i].FunctionCall = &geminiFunctionCall{id: id(i), Name: "f"}
			results[i].FunctionResponse = &geminiFuncResponse{id: id(n - 1 - i), given: "f"}
		}
		start := time.Now()
		orderResults(calls, results)
		if took := time.Since(start); took > 10*time.Second || results[7].FunctionResponse.id != id(7) {
			t.Errorf("%s: %v, result 7 is %s", name, took, results[7].FunctionResponse.id)
		}
	}
}
