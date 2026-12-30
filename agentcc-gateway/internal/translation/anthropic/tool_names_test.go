package anthropic_test

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// longStart alone is longer than the 64 characters that a provider takes in a name.
var longStart = strings.Repeat("documents_", 7)

const greeting = `"messages":[{"role":"user","content":"hi"}]`

// translateTools is the request that a provider gets for tools with these names and the
// other fields of the body, and the short names with the client's own. The handler takes
// those out of the request, too.
func translateTools(t *testing.T, names []string, fields string) (*models.ChatCompletionRequest, map[string]string) {
	t.Helper()
	tools := make([]map[string]any, 0, len(names))
	for _, name := range names {
		tools = append(tools, map[string]any{"name": name, "input_schema": map[string]any{"type": "object"}})
	}
	list, err := json.Marshal(tools)
	if err != nil {
		t.Fatal(err)
	}
	req, _, err := tr.RequestToCanonical([]byte(`{"model":"m","max_tokens":9,"tools":` + string(list) + `,` + fields + `}`))
	if err != nil {
		t.Fatal(err)
	}
	var mapping map[string]string
	if raw, ok := req.Extra["tool_name_mapping"]; ok {
		if err := json.Unmarshal(raw, &mapping); err != nil {
			t.Fatal(err)
		}
		delete(req.Extra, "tool_name_mapping")
	}
	return req, mapping
}

// historyOf is a conversation in which each of these tools was called and answered.
func historyOf(t *testing.T, names ...string) string {
	t.Helper()
	messages := []any{map[string]any{"role": "user", "content": "hi"}}
	for i, name := range names {
		id := fmt.Sprintf("call_%d", i)
		call := map[string]any{"type": "tool_use", "id": id, "name": name, "input": map[string]any{}}
		result := map[string]any{"type": "tool_result", "tool_use_id": id, "content": "done"}
		messages = append(messages, map[string]any{"role": "assistant", "content": []any{call}}, map[string]any{"role": "user", "content": []any{result}})
	}
	list, err := json.Marshal(messages)
	if err != nil {
		t.Fatal(err)
	}
	return `"messages":` + string(list)
}

// calledNames are the names of the calls in the history of req.
func calledNames(req *models.ChatCompletionRequest) []string {
	var names []string
	for _, m := range req.Messages {
		for _, call := range m.ToolCalls {
			names = append(names, call.Function.Name)
		}
	}
	return names
}

// answeredNames are the names that the client gets when the provider calls names.
func answeredNames(t *testing.T, mapping map[string]string, names ...string) []string {
	t.Helper()
	message := models.Message{Role: "assistant"}
	for i, name := range names {
		message.ToolCalls = append(message.ToolCalls, models.ToolCall{ID: fmt.Sprintf("call_%d", i), Type: "function", Function: models.FunctionCall{Name: name, Arguments: "{}"}})
	}
	body, err := tr.ResponseFromCanonicalWithMapping(&models.ChatCompletionResponse{ID: "c", Model: "m", Choices: []models.Choice{{Message: message, FinishReason: "tool_calls"}}}, mapping)
	if err != nil {
		t.Fatal(err)
	}
	var answer struct {
		Content []anthropic.ContentBlock `json:"content"`
	}
	if err := json.Unmarshal(body, &answer); err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, block := range answer.Content {
		got = append(got, block.Name)
	}
	return got
}

// streamedNames is answeredNames for a stream.
func streamedNames(t *testing.T, mapping map[string]string, names ...string) []string {
	t.Helper()
	var chunks []models.StreamChunk
	for i, name := range names {
		call := models.ToolCallDelta{Index: i, ID: fmt.Sprintf("call_%d", i), Function: &models.FunctionCallDelta{Name: name, Arguments: "{}"}}
		chunks = append(chunks, models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{call}}}}})
	}
	chunks = append(chunks, models.StreamChunk{Choices: []models.StreamChoice{{FinishReason: strPtr("tool_calls")}}})
	events, errs := tr.StreamEventsFromCanonicalWithMapping(context.Background(), nil, feedChunks(chunks), mapping)
	var got []string
	for _, event := range collectEvents(t, events, errs) {
		if block, ok := event["content_block"].(map[string]interface{}); ok {
			name, _ := block["name"].(string)
			got = append(got, name)
		}
	}
	return got
}

// Two tools whose first 64 characters are the same stay two tools for the provider, and a
// call of either comes back under its own name.
func TestLongToolNamesThatBeginTheSameStayApart(t *testing.T) {
	names := []string{longStart + "search", longStart + "delete", "look"}
	req, mapping := translateTools(t, names, greeting)
	var sent []string
	for i, tool := range req.Tools {
		name, declared := tool.Function.Name, ""
		if len(names[i]) > 64 {
			declared = names[i]
		}
		if len(name) > 64 || slices.Contains(sent, name) || tool.DeclaredName != declared {
			t.Errorf("%s is sent as %q beside %v, declared as %q", names[i], name, sent, tool.DeclaredName)
		}
		sent = append(sent, name)
	}
	if len(sent) != 3 || sent[2] != "look" || len(mapping) != 2 {
		t.Fatalf("the provider gets %v, the names to restore are %v", sent, mapping)
	}
	if got := answeredNames(t, mapping, sent...); !slices.Equal(got, names) {
		t.Errorf("an answer has the names %v, want %v", got, names)
	}
	if got := streamedNames(t, mapping, sent...); !slices.Equal(got, names) {
		t.Errorf("a stream has the names %v, want %v", got, names)
	}
	wire, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(wire), longStart) {
		t.Errorf("the provider gets a name as it was declared: %s", wire)
	}
}

// The next request of a tool loop has the call under the client's name. The provider gets
// it under the one that it knows the tool by, also when the tool is offered no more.
func TestALongToolNameIsTheSameOnEveryTurn(t *testing.T) {
	search, remove := longStart+"search", longStart+"delete"
	first, mapping := translateTools(t, []string{search, remove}, greeting)
	shortSearch, shortRemove := first.Tools[0].Function.Name, first.Tools[1].Function.Name

	answered := answeredNames(t, mapping, shortRemove, shortSearch)
	second, _ := translateTools(t, []string{search, remove}, historyOf(t, answered...))
	if second.Tools[0].Function.Name != shortSearch || second.Tools[1].Function.Name != shortRemove {
		t.Errorf("the second turn offers %q and %q, the first %q and %q", second.Tools[0].Function.Name, second.Tools[1].Function.Name, shortSearch, shortRemove)
	}
	if got := calledNames(second); !slices.Equal(got, []string{shortRemove, shortSearch}) {
		t.Errorf("the history calls %v, want %q and %q", got, shortRemove, shortSearch)
	}

	for _, offered := range [][]string{{search}, {"look"}, nil} {
		later, restore := translateTools(t, offered, historyOf(t, remove))
		if got := calledNames(later); !slices.Equal(got, []string{shortRemove}) {
			t.Errorf("with the tools %v the history calls %v, want %q", offered, got, shortRemove)
		}
		if got := answeredNames(t, restore, shortRemove); !slices.Equal(got, []string{remove}) {
			t.Errorf("with the tools %v a call comes back as %v, want %q", offered, got, remove)
		}
	}
}

func TestToolChoiceOfALongToolName(t *testing.T) {
	names := []string{longStart + "search", longStart + "delete", "look"}
	for i, name := range names {
		req, _ := translateTools(t, names, `"tool_choice":{"type":"tool","name":"`+name+`"},`+greeting)
		if chosen, ok := models.NamedToolChoice(req.ToolChoice); !ok || chosen != req.Tools[i].Function.Name {
			t.Errorf("%s: tool_choice is %s, the tool is sent as %q", name, req.ToolChoice, req.Tools[i].Function.Name)
		}
	}
	req, _ := translateTools(t, names, `"tool_choice":{"type":"any"},`+greeting)
	if string(req.ToolChoice) != `"required"` {
		t.Errorf("tool_choice is %s, want required", req.ToolChoice)
	}
}

// A name that fits is the client's own, also when it is what a long one would become:
// then the long one becomes another.
func TestAShortenedToolNameTakesNoOtherTools(t *testing.T) {
	long := longStart + "search"
	alone, _ := translateTools(t, []string{long}, greeting)
	taken := alone.Tools[0].Function.Name
	for _, tc := range []struct {
		name, fields string
		tools        []string
	}{
		{"declared before it", greeting, []string{taken, long}},
		{"declared after it", greeting, []string{long, taken}},
		{"called before", historyOf(t, taken, long), []string{long}},
	} {
		req, mapping := translateTools(t, tc.tools, tc.fields)
		again, _ := translateTools(t, tc.tools, tc.fields)
		if _, ok := mapping[taken]; ok || len(mapping) != 1 {
			t.Errorf("%s: the names to restore are %v", tc.name, mapping)
		}
		var other string
		for i, tool := range req.Tools {
			if tc.tools[i] == long {
				other = tool.Function.Name
			} else if tool.Function.Name != taken || tool.DeclaredName != "" {
				t.Errorf("%s: %q is sent as %q", tc.name, taken, tool.Function.Name)
			}
			if again.Tools[i].Function.Name != tool.Function.Name {
				t.Errorf("%s: the same request has %q, then %q", tc.name, tool.Function.Name, again.Tools[i].Function.Name)
			}
		}
		if other == taken || len(other) > 64 {
			t.Errorf("%s: %q is sent as %q", tc.name, long, other)
		}
		if got := answeredNames(t, mapping, taken, other); !slices.Equal(got, []string{taken, long}) {
			t.Errorf("%s: the calls come back as %v", tc.name, got)
		}
		if called := calledNames(req); len(called) > 0 && !slices.Equal(called, []string{taken, other}) {
			t.Errorf("%s: the history calls %v, want %q and %q", tc.name, called, taken, other)
		}
	}
}

func TestToolNamesOfUpTo64CharactersStayAsTheyAre(t *testing.T) {
	names := []string{"look", longStart[:64]}
	req, mapping := translateTools(t, names, historyOf(t, names...))
	for i, tool := range req.Tools {
		if tool.Function.Name != names[i] || tool.DeclaredName != "" {
			t.Errorf("%q is sent as %q, declared as %q", names[i], tool.Function.Name, tool.DeclaredName)
		}
	}
	if got := calledNames(req); !slices.Equal(got, names) || mapping != nil {
		t.Errorf("the history calls %v, the names to restore are %v", got, mapping)
	}
}

// providerName is what OpenAI and most other providers take as the name of a function.
var providerName = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,64}$`)

// A long name can have characters that a provider does not take. Its short form has none of
// them, and the client gets the name back with all of them.
func TestAShortenedToolNameHasOnlyWhatAProviderTakes(t *testing.T) {
	names := []string{
		strings.Repeat("read files ", 7),
		strings.Repeat("docs.v1:", 8) + "search",
		strings.Repeat("docs:v1.", 8) + "search", // begins as the one before it, without its punctuation
		strings.Repeat(`srv/tool\`, 8) + `"run"`,
		strings.Repeat("<a&b>\n", 12),
		"a" + strings.Repeat("é", 40),
		strings.Repeat("é", 40),
		strings.Repeat("検索", 12),
		strings.Repeat("🔧", 20),
		strings.Repeat("-", 70),
	}
	req, mapping := translateTools(t, names, historyOf(t, names...))
	var sent []string
	for i, tool := range req.Tools {
		name := tool.Function.Name
		if !providerName.MatchString(name) || slices.Contains(sent, name) || tool.DeclaredName != names[i] {
			t.Errorf("%q is sent as %q beside %v, declared as %q", names[i], name, sent, tool.DeclaredName)
		}
		sent = append(sent, name)
	}
	if got := calledNames(req); !slices.Equal(got, sent) {
		t.Errorf("the history calls %v, want %v", got, sent)
	}
	if got := answeredNames(t, mapping, sent...); !slices.Equal(got, names) {
		t.Errorf("an answer has the names %q, want %q", got, names)
	}
	if got := streamedNames(t, mapping, sent...); !slices.Equal(got, names) {
		t.Errorf("a stream has the names %q, want %q", got, names)
	}

	for i, name := range names {
		choice, err := json.Marshal(map[string]string{"type": "tool", "name": name})
		if err != nil {
			t.Fatal(err)
		}
		// Another tool has the short form of this one already.
		req, mapping := translateTools(t, []string{sent[i], name}, `"tool_choice":`+string(choice)+`,`+greeting)
		other := req.Tools[1].Function.Name
		if req.Tools[0].Function.Name != sent[i] || other == sent[i] || !providerName.MatchString(other) {
			t.Errorf("%q and %q are sent as %q and %q", sent[i], name, req.Tools[0].Function.Name, other)
		}
		if chosen, ok := models.NamedToolChoice(req.ToolChoice); !ok || chosen != other {
			t.Errorf("%q: tool_choice is %s, the tool is sent as %q", name, req.ToolChoice, other)
		}
		if got := answeredNames(t, mapping, sent[i], other); !slices.Equal(got, []string{sent[i], name}) {
			t.Errorf("the calls come back as %q, want %q and %q", got, sent[i], name)
		}
	}
}

// A call of a custom tool has free text for its arguments. Only its name is shortened: the
// text goes on as it was, and the client's name is there to restore.
func TestACustomCallWithALongNameKeepsItsText(t *testing.T) {
	name := longStart + "run"
	const text = " print(\"<a & b>\")\n\t{not: json, " // neither JSON nor trimmed
	call := models.ToolCall{ID: "call_0", Type: models.ToolTypeCustom, Function: models.FunctionCall{Name: name, Arguments: text}}
	req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "assistant", ToolCalls: []models.ToolCall{call}}}}
	anthropic.ShortenToolNames(req)

	got := req.Messages[0].ToolCalls[0]
	if !providerName.MatchString(got.Function.Name) {
		t.Errorf("%q is sent as %q", name, got.Function.Name)
	}
	if got.ID != call.ID || !got.IsCustom() || got.Function.Arguments != text {
		t.Errorf("the call is sent as %+v, want the type, the id and the text of %+v", got, call)
	}
	var mapping map[string]string
	if err := json.Unmarshal(req.Extra["tool_name_mapping"], &mapping); err != nil {
		t.Fatal(err)
	}
	if len(mapping) != 1 || mapping[got.Function.Name] != name {
		t.Errorf("the names to restore are %v, want %q for %q", mapping, name, got.Function.Name)
	}
}

// LeaveOutServerTools keeps a tool that the history calls, also under a long name.
func TestACalledServerToolWithALongNameStays(t *testing.T) {
	name := longStart + "web"
	body := []byte(`{"model":"m","max_tokens":9,"tools":[{"type":"web_search_20250305","name":"` + name + `"}],` + historyOf(t, name) + `}`)
	req, _, err := tr.RequestToCanonical(body)
	if err != nil {
		t.Fatal(err)
	}
	if drops := anthropic.LeaveOutServerTools(body, req); len(drops) != 0 || len(req.Tools) != 1 || req.Tools[0].DeclaredName != name {
		t.Errorf("the tools are %v, named %v", req.Tools, drops)
	}
}
