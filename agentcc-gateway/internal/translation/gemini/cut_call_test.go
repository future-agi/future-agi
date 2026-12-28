package gemini

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// plainAnswer and streamedAnswer are an answer with a text, when there is one, and calls
// with these arguments, in Google's format.
func plainAnswer(t *testing.T, finish, text string, arguments ...string) string {
	t.Helper()
	message := models.Message{Role: "assistant"}
	if text != "" {
		message.Content, _ = json.Marshal(text)
	}
	for i, args := range arguments {
		message.ToolCalls = append(message.ToolCalls, models.ToolCall{ID: fmt.Sprint("c", i+1), Type: "function", Function: models.FunctionCall{Name: "run", Arguments: args}})
	}
	body, err := New().ResponseFromCanonical(&models.ChatCompletionResponse{Model: "m", Choices: []models.Choice{{Message: message, FinishReason: finish}}})
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}

func streamedAnswer(t *testing.T, finish, text string, arguments ...string) string {
	t.Helper()
	chunks := make(chan models.StreamChunk, 2+2*len(arguments))
	add := func(delta models.Delta, finish *string) {
		chunks <- models.StreamChunk{ID: "c", Model: "m", Choices: []models.StreamChoice{{Delta: delta, FinishReason: finish}}}
	}
	if text != "" {
		add(models.Delta{Content: &text}, nil)
	}
	for i, args := range arguments {
		half := len(args) / 2
		add(models.Delta{ToolCalls: []models.ToolCallDelta{{Index: i, ID: fmt.Sprint("c", i+1), Function: &models.FunctionCallDelta{Name: "run", Arguments: args[:half]}}}}, nil)
		add(models.Delta{ToolCalls: []models.ToolCallDelta{{Index: i, Function: &models.FunctionCallDelta{Arguments: args[half:]}}}}, nil)
	}
	if finish != "" {
		add(models.Delta{}, &finish)
	}
	close(chunks)
	events, errs := New().StreamEventsFromCanonical(t.Context(), &models.RequestContext{}, chunks)
	streamed := ""
	for event := range events {
		streamed += string(event)
	}
	if err := <-errs; err != nil {
		t.Fatal(err)
	}
	return streamed
}

// A client in Google's format gets no call that the model did not write whole. One that was
// cut off or cannot be read is left out, the calls and the text beside it stay, and the end
// says why, also when the provider ended the answer as if the call were ready.
func TestACallThatCannotBeReadIsLeftOut(t *testing.T) {
	const cut, whole, broken = `{"command":"build","dry_run":tru`, `{"command":"build","dry_run":true}`, `{'command': 'build'}`
	call := func(n int, args string) string {
		return fmt.Sprintf(`{"functionCall":{"id":"c%d","name":"run","args":%s}}`, n, args)
	}
	const text, none = `{"text":"I run it."}`, `{"text":""}`
	for _, tc := range []struct {
		finish, text string
		arguments    []string
		want         string // the finishReason
		parts        []string
	}{
		{"tool_calls", "I run it.", []string{cut}, "MAX_TOKENS", []string{text}},
		{"length", "I run it.", []string{cut}, "MAX_TOKENS", []string{text}},
		{"stop", "", []string{cut}, "MAX_TOKENS", nil},
		{"", "", []string{cut}, "MAX_TOKENS", nil}, // the stream ends without a reason
		{"content_filter", "I run it.", []string{cut}, "SAFETY", []string{text}},
		{"content_filter", "", []string{cut}, "SAFETY", nil},
		{"length", "", []string{whole, cut}, "MAX_TOKENS", []string{call(1, whole)}},
		{"tool_calls", "I run it.", []string{whole, whole, cut}, "MAX_TOKENS", []string{text, call(1, whole), call(2, whole)}},
		{"tool_calls", "", []string{cut, whole}, "MAX_TOKENS", []string{call(2, whole)}},
		{"tool_calls", "I run it.", []string{broken}, "MALFORMED_FUNCTION_CALL", []string{text}},
		{"tool_calls", "", []string{broken}, "MALFORMED_FUNCTION_CALL", nil},
		{"tool_calls", "", []string{broken, whole}, "MALFORMED_FUNCTION_CALL", []string{call(2, whole)}},
		{"length", "", []string{broken}, "MAX_TOKENS", nil},
		{"tool_calls", "", []string{whole}, "STOP", []string{call(1, whole)}},
		{"length", "", []string{whole}, "MAX_TOKENS", []string{call(1, whole)}},
		{"tool_calls", "", []string{``}, "STOP", []string{call(1, `{}`)}}, // it has no parameters
		{"tool_calls", "", []string{` `}, "STOP", []string{call(1, `{}`)}},
		{"tool_calls", "", []string{`{}`}, "STOP", []string{call(1, `{}`)}},
		{"length", "", []string{``}, "MAX_TOKENS", nil}, // its parameters can be what is missing
		{"length", "", []string{``, ``}, "MAX_TOKENS", []string{call(1, `{}`)}},
		{"length", "", []string{`{}`}, "MAX_TOKENS", []string{call(1, `{}`)}},
	} {
		for form, answer := range map[string]string{"plain": plainAnswer(t, tc.finish, tc.text, tc.arguments...), "streamed": streamedAnswer(t, tc.finish, tc.text, tc.arguments...)} {
			calls := strings.Count(strings.Join(tc.parts, ","), "functionCall")
			if !strings.Contains(answer, `"finishReason":"`+tc.want+`"`) || strings.Count(answer, "finishReason") != 1 || strings.Count(answer, "functionCall") != calls {
				t.Errorf("%s, %q with %q: want %s and %d calls: %s", form, tc.finish, tc.arguments, tc.want, calls, answer)
			}
			for _, part := range tc.parts {
				if !strings.Contains(answer, part) {
					t.Errorf("%s, %q with %q: no %s in %s", form, tc.finish, tc.arguments, part, answer)
				}
			}
			// Nothing is left: an empty text, and nothing in a blocked answer.
			if len(tc.parts) == 0 && strings.Contains(answer, `"parts":[`+none+`]`) == (tc.want == "SAFETY") {
				t.Errorf("%s, %q with %q: the turn without a part is %s", form, tc.finish, tc.arguments, answer)
			}
		}
	}
}

// Some servers write a finish_reason on every chunk, and a piece of a call can come after
// the end went out. When that call is left out, a last event says why.
func TestALateCallThatCannotBeReadIsLeftOut(t *testing.T) {
	all := streamOf(t, `{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}`,
		`{"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"run","arguments":"{\"command\":\"bu"}}]}}]}`)
	if strings.Contains(all, "functionCall") || !strings.Contains(all[strings.LastIndex(all, "data: "):], `"finishReason":"MAX_TOKENS"`) {
		t.Errorf("the stream is %s", all)
	}
}

// streamOf is the stream of these chunks, each written as JSON, in Google's format.
func streamOf(t *testing.T, chunks ...string) string {
	t.Helper()
	ch := make(chan models.StreamChunk, len(chunks))
	for _, c := range chunks {
		var chunk models.StreamChunk
		if err := json.Unmarshal([]byte(c), &chunk); err != nil {
			t.Fatal(err)
		}
		ch <- chunk
	}
	close(ch)
	events, _ := New().StreamEventsFromCanonical(t.Context(), &models.RequestContext{}, ch)
	all := ""
	for event := range events {
		all += string(event)
	}
	return all
}

// Some servers repeat the finish_reason after the usage. That is no other end: the reason of
// a call that was left out stays the last one that the client hears.
func TestARepeatedEndKeepsTheReasonOfACutCall(t *testing.T) {
	const end, usage = `{"choices":[{"index":0,"delta":{},"finish_reason":"%s"}]}`, `{"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}`
	for _, tc := range []struct{ arguments, first, second, want string }{
		{`{"command":"bu`, "tool_calls", "tool_calls", "MAX_TOKENS"},
		{`{"command":"bu`, "tool_calls", "stop", "MAX_TOKENS"}, // both are STOP
		{`{"command":"bu`, "tool_calls", "length", "MAX_TOKENS"},
		{`{'command': 1}`, "tool_calls", "tool_calls", "MALFORMED_FUNCTION_CALL"},
		{`{"command":1}`, "tool_calls", "tool_calls", "STOP"},
		{`{"command":1}`, "stop", "length", "STOP MAX_TOKENS"}, // another reason is another end
		{`{"command":"bu`, "tool_calls", "content_filter", "MAX_TOKENS SAFETY"},
	} {
		piece, _ := json.Marshal(tc.arguments)
		all := streamOf(t, `{"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"run","arguments":`+string(piece)+`}}]}}]}`,
			fmt.Sprintf(end, tc.first), usage, fmt.Sprintf(end, tc.second))
		var got []string
		for _, part := range strings.Split(all, `"finishReason":"`)[1:] {
			got = append(got, part[:strings.Index(part, `"`)])
		}
		if strings.Join(got, " ") != tc.want {
			t.Errorf("%s, %s and then %s: the reasons are %q, want %s: %s", tc.arguments, tc.first, tc.second, got, tc.want, all)
		}
	}
}

// A provider may number its calls as it likes: each one goes out, in the order of the numbers.
func TestACallWithAHighNumberIsNotLost(t *testing.T) {
	piece := func(index int, name string) string {
		return fmt.Sprintf(`{"choices":[{"index":0,"delta":{"tool_calls":[{"index":%d,"id":"c-%s","function":{"name":"%s","arguments":"{\"a\":1}"}}]}}]}`, index, name, name)
	}
	all := streamOf(t, piece(5, "last"), piece(2, "first"), `{"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}`)
	if want := `"parts":[{"functionCall":{"id":"c-first","name":"first","args":{"a":1}}},{"functionCall":{"id":"c-last","name":"last","args":{"a":1}}}]`; !strings.Contains(all, want) {
		t.Errorf("no %s in %s", want, all)
	}
}

// With several candidates their pieces come in turn, or beside each other. The answer has
// the one that came first, as an answer that is not streamed: nothing of the others is
// mixed into its text or its calls, and only its own end ends it.
func TestAStreamHasOneCandidate(t *testing.T) {
	piece := func(candidate int, name, arguments string) string {
		quoted, _ := json.Marshal(arguments)
		return fmt.Sprintf(`{"index":%d,"delta":{"tool_calls":[{"index":0,"id":"c%d","function":{"name":%q,"arguments":%s}}]}}`, candidate, candidate, name, quoted)
	}
	text := func(candidate int, text string) string {
		return fmt.Sprintf(`{"index":%d,"delta":{"content":%q}}`, candidate, text)
	}
	end := func(candidate int, reason string) string {
		return fmt.Sprintf(`{"index":%d,"delta":{},"finish_reason":%q}`, candidate, reason)
	}
	const usage = `{"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}`
	for name, tc := range map[string]struct {
		first  int
		pieces []string // of the first and the other candidate, in turn
	}{
		"in turn":            {0, []string{text(0, "I run"), text(1, "Me too"), text(0, " it."), piece(0, "run", `{"a":`), piece(1, "stop", `{"b":`), piece(0, "", `1}`), piece(1, "", `2}`), end(0, "tool_calls"), end(1, "tool_calls")}},
		"the other ends":     {0, []string{text(0, "I run"), end(1, "stop"), text(0, " it."), piece(0, "run", `{"a":1}`), end(0, "tool_calls"), piece(1, "stop", `{"b":`), end(1, "length")}},
		"beside each other":  {0, []string{text(0, "I run") + "," + text(1, "Me too"), text(1, "!") + "," + text(0, " it."), piece(0, "run", `{"a":1}`) + "," + piece(1, "stop", `{"b":2}`), end(0, "tool_calls") + "," + end(1, "stop")}},
		"another number":     {1, []string{text(1, "I run"), text(0, "Me too"), text(1, " it."), piece(1, "run", `{"a":1}`), end(0, "stop"), end(1, "tool_calls")}},
		"only one, numbered": {3, []string{text(3, "I run"), text(3, " it."), piece(3, "run", `{"a":1}`), end(3, "tool_calls")}},
	} {
		var chunks []string
		for _, p := range tc.pieces {
			chunks = append(chunks, `{"choices":[`+p+`]}`)
		}
		all := streamOf(t, append(chunks, usage)...)
		said := strings.NewReplacer(`"parts":[{"text":""}]`, "").Replace(all)
		if strings.Contains(said, "Me too") || strings.Contains(said, `"stop"`) || strings.Count(said, `"finishReason":"STOP"`) != 1 || strings.Count(said, "finishReason") != 1 ||
			!strings.Contains(said, `{"text":"I run"}`) || !strings.Contains(said, `{"text":" it."}`) ||
			strings.Count(said, "functionCall") != 1 || !strings.Contains(said, fmt.Sprintf(`{"functionCall":{"id":"c%d","name":"run","args":{"a":1}}}`, tc.first)) || strings.Count(said, "usageMetadata") != 1 {
			t.Errorf("%s: the stream is %s", name, all)
		}
	}
}

// Some servers stream parallel calls under one number. A new id with a name after a whole
// call begins another one. A server that writes a new id on each piece has one call.
func TestTwoCallsUnderOneNumberStayTwo(t *testing.T) {
	piece := func(index int, id, name, arguments string) string {
		quoted, _ := json.Marshal(arguments)
		return fmt.Sprintf(`{"choices":[{"index":0,"delta":{"tool_calls":[{"index":%d,"id":%q,"function":{"name":%q,"arguments":%s}}]}}]}`, index, id, name, quoted)
	}
	call := func(id, name, args string) string {
		return fmt.Sprintf(`{"functionCall":{"id":%q,"name":%q,"args":%s}}`, id, name, args)
	}
	for name, tc := range map[string]struct {
		pieces []string
		want   []string
	}{
		"each in one piece":          {[]string{piece(0, "a", "run", `{"n":1}`), piece(0, "b", "stop", `{"n":2}`), piece(0, "c", "run", `{}`)}, []string{call("a", "run", `{"n":1}`), call("b", "stop", `{"n":2}`), call("c", "run", `{}`)}},
		"each in pieces":             {[]string{piece(0, "a", "run", ``), piece(0, "", "", `{"n":`), piece(0, "", "", `1}`), piece(0, "b", "run", ``), piece(0, "", "", `{"n":2}`)}, []string{call("a", "run", `{"n":1}`), call("b", "run", `{"n":2}`)}},
		"beside another number":      {[]string{piece(1, "a", "run", `{"n":1}`), piece(0, "b", "run", `{"n":2}`), piece(1, "c", "run", `{"n":3}`)}, []string{call("b", "run", `{"n":2}`), call("a", "run", `{"n":1}`), call("c", "run", `{"n":3}`)}},
		"a new id on each piece":     {[]string{piece(0, "a", "run", `{"n":`), piece(0, "b", "run", `1`), piece(0, "c", "run", `}`)}, []string{call("a", "run", `{"n":1}`)}},
		"a new id without a name":    {[]string{piece(0, "a", "run", `{"n":1}`), piece(0, "b", "", ` `)}, []string{call("a", "run", `{"n":1}`)}},
		"the same id and name again": {[]string{piece(0, "a", "run", `{"n":1}`), piece(0, "a", "run", ``)}, []string{call("a", "run", `{"n":1}`)}},
	} {
		all := streamOf(t, append(tc.pieces, `{"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}`)...)
		if want := `"parts":[` + strings.Join(tc.want, ",") + `]`; !strings.Contains(all, want) || !strings.Contains(all, `"finishReason":"STOP"`) {
			t.Errorf("%s: no %s in %s", name, want, all)
		}
	}
}
