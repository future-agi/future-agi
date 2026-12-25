package gemini

import (
	"context"
	"encoding/json"
	"strconv"
	"strings"
	"testing"
	"time"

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

// Some servers give two calls one id, or begin with the same ids in every answer. A result
// goes to a call of its own function, and to one that was made before it.
func TestAnIDThatRepeatsKeepsTheFunctionAndTheTurn(t *testing.T) {
	call := func(id, name, args string) string {
		return `{"functionCall":{"id":"` + id + `","name":"` + name + `","args":{"is":"` + args + `"}}}`
	}
	result := func(id, name, text string) string {
		if name != "" {
			name = `"name":"` + name + `",`
		}
		return `{"functionResponse":{"id":"` + id + `",` + name + `"response":{"output":"` + text + `"}}}`
	}
	turns := func(parts ...string) string {
		role := []string{"model", "user"}
		for i, p := range parts {
			parts[i] = `{"role":"` + role[i%2] + `","parts":[` + p + `]}`
		}
		return `{"contents":[` + strings.Join(parts, ",") + `]}`
	}
	for name, tc := range map[string]struct {
		body string
		want map[string]string // the call and its result
	}{
		"two functions, one id": {turns(call("x", "get_balance", "balance")+","+call("x", "get_limit", "limit"), result("x", "get_limit", "5000")+","+result("x", "get_balance", "100")),
			map[string]string{"balance": "100", "limit": "5000"}},
		"the call before it has no result": {turns(call("call_0", "ask_user", "ask"), `{"text":"No."}`, call("call_0", "search", "search"), result("call_0", "search", "found")),
			map[string]string{"search": "found"}},
		"nor has an earlier one of the same function": {turns(call("call_0", "search", "first"), `{"text":"Again."}`, call("call_0", "search", "second"), result("call_0", "search", "found")),
			map[string]string{"second": "found"}},
		"two calls of one function, one id, one turn": {turns(call("x", "search", "first")+","+call("x", "search", "second"), result("x", "search", "1")+","+result("x", "search", "2")),
			map[string]string{"first": "1", "second": "2"}},
		"a result that names no function": {turns(call("a", "get_balance", "balance")+","+call("b", "get_limit", "limit"), result("b", "", "5000")+","+result("a", "", "100")),
			map[string]string{"balance": "100", "limit": "5000"}},
		"an id of a call that comes later": {turns(call("a", "search", "first"), result("b", "search", "1"), call("b", "search", "second"), result("b", "search", "2")),
			map[string]string{"first": "1", "second": "2"}},
	} {
		got := resultsOf(t, tc.body)
		for call, want := range tc.want {
			if text := got[`{"is":"`+call+`"}`]; !strings.Contains(text, `\"output\":\"`+want+`\"`) {
				t.Errorf("%s: %s got %q, want %s; all: %v", name, call, text, want, got)
			}
		}
		if len(got) != len(tc.want) {
			t.Errorf("%s: %d calls have a result, want %d: %v", name, len(got), len(tc.want), got)
		}
	}
}

// Each result costs the same, however long the history is.
func TestALongHistoryOfCallsTakesNoLongerPerCall(t *testing.T) {
	const calls = 400_000
	for name, id := range map[string]func(i int) givenID{
		"no ids":        func(int) givenID { return "" },
		"one id":        func(int) givenID { return "call_0" },
		"ids of theirs": func(i int) givenID { return givenID("call_" + strconv.Itoa(i)) },
	} {
		history := make([]geminiFunctionCall, calls)
		start, ids := time.Now(), newCallIDs()
		for i := range history {
			history[i] = geminiFunctionCall{ID: id(i), Name: "f"}
			ids.add(&history[i])
		}
		for i := range history {
			ids.turn++
			called := ids.next(&history[i])
			ids.turn++
			if got := ids.answered(&geminiFuncResponse{ID: id(i), Name: "f"}); got != called {
				t.Fatalf("%s: the result of call %d went to %s, not to %s", name, i, got, called)
			}
			if took := time.Since(start); took > 20*time.Second {
				t.Fatalf("%s: %d of %d calls took %v", name, i, calls, took)
			}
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

// A client that sends an id in another form is answered, as it was before ids were read.
func TestAnIDInAnotherFormCostsNoRequest(t *testing.T) {
	for _, ids := range [][2]string{{`1`, `2`}, {`"1"`, `2`}, {`null`, `null`}, {`{"a":1}`, `[2]`}, {`true`, `false`}} {
		calls := `{"role":"model","parts":[{"functionCall":{"id":` + ids[0] + `,"name":"f","args":{}}},{"functionCall":{"id":` + ids[1] + `,"name":"f","args":{}}}]}`
		results := `{"role":"user","parts":[{"functionResponse":{"id":` + ids[0] + `,"name":"f","response":{}}},{"functionResponse":{"id":` + ids[1] + `,"name":"f","response":{}}}]}`
		req, _, err := (&Translator{}).RequestToCanonical([]byte(`{"contents":[` + calls + `,` + results + `]}`))
		if err != nil {
			t.Errorf("%v: %v", ids, err)
			continue
		}
		for i, call := range req.Messages[0].ToolCalls {
			if req.Messages[i+1].ToolCallID != call.ID {
				t.Errorf("%v: result %d goes to another call", ids, i)
			}
		}
	}
	var call geminiFunctionCall
	if err := json.Unmarshal([]byte(`{"id":7,"name":"f"}`), &call); err != nil || call.ID != "7" {
		t.Errorf("a number: id %q, %v", call.ID, err)
	}
}
