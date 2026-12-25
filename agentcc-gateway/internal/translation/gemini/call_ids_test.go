package gemini

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Two calls of one function, Paris and Rome, and their results in the other order.
func resultsOf(t *testing.T, body string) map[string]string {
	t.Helper()
	req, _, err := (&Translator{}).RequestToCanonical([]byte(body))
	if err != nil {
		t.Fatal(err)
	}
	city, results := map[string]string{}, map[string]string{}
	for _, m := range req.Messages {
		for _, tc := range m.ToolCalls {
			city[tc.ID] = tc.Function.Arguments
		}
		if m.Role == "tool" {
			results[city[m.ToolCallID]] = string(m.Content)
		}
	}
	return results
}

func TestAResultAnswersTheCallWithItsID(t *testing.T) {
	call := func(id, city string) string {
		return `{"functionCall":{` + id + `"name":"get_weather","args":{"city":"` + city + `"}}}`
	}
	result := func(id, text string) string {
		return `{"functionResponse":{` + id + `"name":"get_weather","response":{"output":"` + text + `"}}}`
	}
	history := func(parts ...string) string {
		return `{"contents":[{"role":"user","parts":[{"text":"Weather?"}]},{"role":"model","parts":[` + parts[0] + `,` + parts[1] + `]},{"role":"user","parts":[` + parts[2] + `,` + parts[3] + `]}]}`
	}
	for name, body := range map[string]string{
		"results turned":             history(call(`"id":"a",`, "Paris"), call(`"id":"b",`, "Rome"), result(`"id":"b",`, "Rome 30"), result(`"id":"a",`, "Paris 21")),
		"no ids, in order":           history(call("", "Paris"), call("", "Rome"), result("", "Paris 21"), result("", "Rome 30")),
		"one id, the other by order": history(call(`"id":"a",`, "Paris"), call(`"id":"b",`, "Rome"), result(`"id":"b",`, "Rome 30"), result("", "Paris 21")),
		"an id nobody gave":          history(call("", "Paris"), call("", "Rome"), result(`"id":"x",`, "Paris 21"), result(`"id":"y",`, "Rome 30")),
	} {
		got := resultsOf(t, body)
		if !strings.Contains(got[`{"city":"Paris"}`], "Paris 21") || !strings.Contains(got[`{"city":"Rome"}`], "Rome 30") {
			t.Errorf("%s: %v", name, got)
		}
	}
	// The same ids again in a later turn mean that turn's calls.
	turn := func(degrees string) string {
		return `{"role":"model","parts":[` + call(`"id":"a",`, "Paris "+degrees) + `]},{"role":"user","parts":[` + result(`"id":"a",`, degrees) + `]}`
	}
	got := resultsOf(t, `{"contents":[`+turn("21")+`,`+turn("22")+`]}`)
	for _, degrees := range []string{"21", "22"} {
		if !strings.Contains(got[`{"city":"Paris `+degrees+`"}`], degrees) {
			t.Errorf("an id used twice: %v", got)
		}
	}
}

// The client gets the id of each call and its arguments as the model wrote them.
func TestACallReachesTheClientWithItsIDAndItsNumbers(t *testing.T) {
	const args = `{"order_id": 1234567890123456789, "price": 0.10}`
	check := func(name string, raw []byte) {
		t.Helper()
		var resp geminiResponse
		if err := json.Unmarshal(raw, &resp); err != nil {
			t.Fatalf("%s: %v in %s", name, err, raw)
		}
		for _, part := range resp.Candidates[0].Content.Parts {
			if c := part.FunctionCall; c != nil {
				if c.ID != "call_1" || string(c.Args) != `{"order_id":1234567890123456789,"price":0.10}` {
					t.Errorf("%s: id %q, args %s", name, c.ID, c.Args)
				}
				return
			}
		}
		t.Errorf("%s: no call in %s", name, raw)
	}
	raw, err := (&Translator{}).ResponseFromCanonical(&models.ChatCompletionResponse{Choices: []models.Choice{{
		Message:      models.Message{Role: "assistant", ToolCalls: []models.ToolCall{{ID: "call_1", Type: "function", Function: models.FunctionCall{Name: "cancel", Arguments: args}}}},
		FinishReason: "tool_calls",
	}}})
	if err != nil {
		t.Fatal(err)
	}
	check("whole", raw)
	done := "tool_calls"
	for name, finish := range map[string]*string{"stream": &done, "stream without a finish reason": nil} {
		chunks := make(chan models.StreamChunk, 3)
		half := len(args) / 2
		chunks <- models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{ID: "call_1", Type: "function", Function: &models.FunctionCallDelta{Name: "cancel", Arguments: args[:half]}}}}}}}
		chunks <- models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{Function: &models.FunctionCallDelta{Arguments: args[half:]}}}}, FinishReason: finish}}}
		close(chunks)
		events, errs := (&Translator{}).StreamEventsFromCanonical(context.Background(), &models.RequestContext{}, chunks)
		var last []byte
		for ev := range events {
			last = ev
		}
		if err := <-errs; err != nil {
			t.Fatal(err)
		}
		check(name, []byte(strings.TrimPrefix(strings.TrimSpace(string(last)), "data: ")))
	}
}
