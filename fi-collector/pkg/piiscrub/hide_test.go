package piiscrub

import (
	"encoding/json"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// hideTestText has nothing for a recognizer to find, so only the hide_io mode
// replaces it.
const hideTestText = "the blue heron waits by the river"

func hideTestSpan(t *testing.T, fill func(ptrace.ResourceSpans, ptrace.Span)) (ptrace.ResourceSpans, ptrace.Span) {
	t.Helper()
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	fill(rs, sp)
	return rs, sp
}

func hideTestWalk(t *testing.T, rs ptrace.ResourceSpans, hide bool) ResourceStats {
	t.Helper()
	c := NewCache()
	if hide {
		c.HideIO()
	}
	st, err := ScrubResourceSpansWithStats(rs, c)
	if err != nil {
		t.Fatalf("walk: %v", err)
	}
	return st
}

func hideTestGet(t *testing.T, m pcommon.Map, key string) pcommon.Value {
	t.Helper()
	v, ok := m.Get(key)
	if !ok {
		t.Fatalf("%s was removed", key)
	}
	return v
}

func hideTestJSON(t *testing.T, rs ptrace.ResourceSpans) string {
	t.Helper()
	td := ptrace.NewTraces()
	rs.CopyTo(td.ResourceSpans().AppendEmpty())
	out, err := (&ptrace.JSONMarshaler{}).MarshalTraces(td)
	if err != nil {
		t.Fatal(err)
	}
	return string(out)
}

func TestHideIOReplacesContentAttributes(t *testing.T) {
	keys := []string{
		"input.value", "output.value", "span.input", "span.output", "raw.input", "Input.Value",
		"gen_ai.prompt", "gen_ai.completion", "gen_ai.input.messages", "gen_ai.output.messages",
		"gen_ai.system_instructions", "user.query", "query", "response", "exception.message",
		"llm.input_messages.0.message.content",
		"llm.output_messages.0.message.tool_calls.0.tool_call.function.arguments",
		"gen_ai.tool.call.arguments", "gen_ai.tool.call.result", "gen_ai.tool.description",
		"llm.tools.0.tool.json_schema", "tool.parameters", "tool_response",
		"ai.toolCall.args", "ai.response.toolCalls", "function_call.result",
		"retrieval.documents.0.document.content", "conversation.recording.mono.combined",
		"assistant_transcript", "db.query.text",
		"traceloop.entity.input", "traceloop.entity.input.role", "langfuse.observation.output",
		"metadata", "metadata.note", "langfuse.trace.metadata.note", "traceloop.association.properties.note",
		"llm.invocation_parameters", "gen_ai.request.parameters", "langfuse.observation.model.parameters",
	}
	rs, sp := hideTestSpan(t, func(rs ptrace.ResourceSpans, sp ptrace.Span) {
		for _, key := range keys {
			sp.Attributes().PutStr(key, hideTestText)
		}
		rs.Resource().Attributes().PutStr("raw.output", hideTestText)
	})
	if st := hideTestWalk(t, rs, true); st.Spans != 1 || st.Unscannable != 0 {
		t.Fatalf("stats = %+v, want one span and nothing unscannable", st)
	}
	for _, key := range keys {
		if got := hideTestGet(t, sp.Attributes(), key).AsString(); got != HiddenIO {
			t.Errorf("%s = %q, want %q", key, got, HiddenIO)
		}
	}
	if got := hideTestGet(t, rs.Resource().Attributes(), "raw.output").Str(); got != HiddenIO {
		t.Errorf("resource raw.output = %q, want %q", got, HiddenIO)
	}
}

// Every value type of a content key is replaced; an empty value stays empty.
func TestHideIOReplacesEveryValueType(t *testing.T) {
	rs, sp := hideTestSpan(t, func(_ ptrace.ResourceSpans, sp ptrace.Span) {
		a := sp.Attributes()
		a.PutEmptyMap("input.value").PutStr("text", hideTestText)
		a.PutEmptySlice("gen_ai.input.messages").AppendEmpty().SetEmptyMap().PutStr("content", hideTestText)
		a.PutEmptyBytes("output.value").FromRaw([]byte(hideTestText))
		a.PutInt("gen_ai.tool.call.result", 42)
		a.PutBool("raw.output", true)
		a.PutStr("gen_ai.completion", "")
		a.PutEmpty("gen_ai.prompt")
	})
	hideTestWalk(t, rs, true)
	for _, key := range []string{"input.value", "gen_ai.input.messages", "output.value", "gen_ai.tool.call.result", "raw.output"} {
		v := hideTestGet(t, sp.Attributes(), key)
		if v.Type() != pcommon.ValueTypeStr || v.Str() != HiddenIO {
			t.Errorf("%s = %q (%s), want %q", key, v.AsString(), v.Type(), HiddenIO)
		}
	}
	if v := hideTestGet(t, sp.Attributes(), "gen_ai.completion"); v.Str() != "" {
		t.Errorf("an empty completion became %q", v.Str())
	}
	if v := hideTestGet(t, sp.Attributes(), "gen_ai.prompt"); v.Type() != pcommon.ValueTypeEmpty {
		t.Errorf("a valueless prompt became %q", v.AsString())
	}
}

// Conversion reads these after the walk: ids, names, models, usage and cost
// keep the type and value they were sent with.
func TestHideIOKeepsStructure(t *testing.T) {
	text := map[string]string{
		"input.mime_type":                    "application/json",
		"fi.span.kind":                       "LLM",
		"llm.request.type":                   "completion",
		"gen_ai.operation.name":              "chat",
		"gen_ai.request.model":               "gpt-4o",
		"gen_ai.response.model":              "gpt-4o",
		"llm.provider":                       "openai",
		"tag.tags":                           `["alpha","beta"]`,
		"session.id":                         "session-a",
		"gen_ai.conversation.id":             "conversation-a",
		"llm.input_messages.0.message.role":  "user",
		"llm.token_count.completion":         "34",
		"gen_ai.cost.input":                  "0.25",
		"gen_ai.prompt.template.name":        "greeting",
		"gen_ai.prompt.template.version":     "3",
		"fi.usage.contribution":              "none",
		"customer.tier":                      "gold",
		"langfuse.observation.usage_details": `{"input":10,"output":"5"}`,
		"llm.output_messages.0.message.tool_calls.0.tool_call.id":            "call_a",
		"llm.output_messages.0.message.tool_calls.0.tool_call.function.name": "lookup",
		"traceloop.association.properties.session_id":                        "session-a",
	}
	rs, sp := hideTestSpan(t, func(_ ptrace.ResourceSpans, sp ptrace.Span) {
		for key, value := range text {
			sp.Attributes().PutStr(key, value)
		}
		sp.Attributes().PutInt("llm.token_count.prompt", 12)
		sp.Attributes().PutDouble("llm.cost.prompt", 0.5)
		sp.Attributes().PutInt("langfuse.observation.prompt.version", 2)
		sp.SetName("llm.call")
	})
	hideTestWalk(t, rs, true)
	for key, want := range text {
		if got := hideTestGet(t, sp.Attributes(), key).AsString(); got != want {
			t.Errorf("%s = %q, want %q", key, got, want)
		}
	}
	if v := hideTestGet(t, sp.Attributes(), "llm.token_count.prompt"); v.Type() != pcommon.ValueTypeInt || v.Int() != 12 {
		t.Errorf("prompt tokens = %q", v.AsString())
	}
	if v := hideTestGet(t, sp.Attributes(), "llm.cost.prompt"); v.Type() != pcommon.ValueTypeDouble || v.Double() != 0.5 {
		t.Errorf("prompt cost = %q", v.AsString())
	}
	if v := hideTestGet(t, sp.Attributes(), "langfuse.observation.prompt.version"); v.Int() != 2 {
		t.Errorf("prompt version = %q", v.AsString())
	}
	if sp.Name() != "llm.call" {
		t.Errorf("span name = %q", sp.Name())
	}
}

// A structural name does not keep text that is too long for one, or a JSON
// document.
func TestHideIOStructuralNamesHoldShortText(t *testing.T) {
	rs, sp := hideTestSpan(t, func(_ ptrace.ResourceSpans, sp ptrace.Span) {
		sp.Attributes().PutStr("llm.input_messages.0.message.name", strings.Repeat(hideTestText+" ", 20))
		sp.Attributes().PutStr("llm.input_messages.1.message.name", `{"content":"`+hideTestText+`"}`)
	})
	hideTestWalk(t, rs, true)
	for _, key := range []string{"llm.input_messages.0.message.name", "llm.input_messages.1.message.name"} {
		if got := hideTestGet(t, sp.Attributes(), key).Str(); got != HiddenIO {
			t.Errorf("%s was kept", key)
		}
	}
}

// Content nested under any other name is hidden in maps, lists and JSON text,
// and the values around it stay.
func TestHideIOFindsNestedContent(t *testing.T) {
	document := `{"step":3,"tier":"gold","messages":[{"role":"user","content":"` + hideTestText + `"}],` +
		`"call":{"name":"lookup","arguments":{"q":"` + hideTestText + `"}},"usage":{"input":10}}`
	quoted, err := json.Marshal(document)
	if err != nil {
		t.Fatal(err)
	}
	rs, sp := hideTestSpan(t, func(_ ptrace.ResourceSpans, sp ptrace.Span) {
		a := sp.Attributes()
		a.PutStr("agent.state", document)
		a.PutStr("agent.state_quoted", string(quoted))
		state := a.PutEmptyMap("agent.snapshot")
		state.PutStr("tier", "gold")
		state.PutInt("step", 3)
		turn := state.PutEmptySlice("turns").AppendEmpty().SetEmptyMap()
		turn.PutStr("role", "user")
		turn.PutStr("content", hideTestText)
		state.PutStr("raw", document)
		// Text cut off in the middle of a document.
		a.PutStr("agent.state_cut", document[:strings.Index(document, "heron")])
		a.PutStr("agent.note", "[done] nothing to hide")
	})
	hideTestWalk(t, rs, true)

	if all := hideTestJSON(t, rs); strings.Contains(all, "blue") {
		t.Fatal("nested content was kept")
	}
	var got struct {
		Step     int    `json:"step"`
		Tier     string `json:"tier"`
		Messages string `json:"messages"`
		Call     struct {
			Name      string `json:"name"`
			Arguments string `json:"arguments"`
		} `json:"call"`
		Usage struct {
			Input int `json:"input"`
		} `json:"usage"`
	}
	if err := json.Unmarshal([]byte(hideTestGet(t, sp.Attributes(), "agent.state").Str()), &got); err != nil {
		t.Fatalf("agent.state is no longer JSON: %v", err)
	}
	if got.Step != 3 || got.Tier != "gold" || got.Messages != HiddenIO || got.Call.Name != "lookup" ||
		got.Call.Arguments != HiddenIO || got.Usage.Input != 10 {
		t.Errorf("agent.state = %+v", got)
	}
	var inner string
	if err := json.Unmarshal([]byte(hideTestGet(t, sp.Attributes(), "agent.state_quoted").Str()), &inner); err != nil {
		t.Fatalf("agent.state_quoted is no longer a JSON string: %v", err)
	}
	if !strings.Contains(inner, `"tier":"gold"`) || !strings.Contains(inner, HiddenIO) {
		t.Errorf("agent.state_quoted = %q", inner)
	}
	state := hideTestGet(t, sp.Attributes(), "agent.snapshot").Map()
	turn := hideTestGet(t, state, "turns").Slice().At(0).Map()
	if hideTestGet(t, state, "tier").Str() != "gold" || hideTestGet(t, state, "step").Int() != 3 ||
		hideTestGet(t, turn, "role").Str() != "user" || hideTestGet(t, turn, "content").Str() != HiddenIO {
		t.Errorf("agent.snapshot = %q", hideTestGet(t, sp.Attributes(), "agent.snapshot").AsString())
	}
	if v := hideTestGet(t, sp.Attributes(), "agent.state_cut").Str(); v != HiddenIO {
		t.Errorf("agent.state_cut = %q, want %q", v, HiddenIO)
	}
	if v := hideTestGet(t, sp.Attributes(), "agent.note").Str(); v != "[done] nothing to hide" {
		t.Errorf("agent.note = %q", v)
	}
}

func TestHideIOReplacesStatusAndEventText(t *testing.T) {
	rs, sp := hideTestSpan(t, func(_ ptrace.ResourceSpans, sp ptrace.Span) {
		sp.Status().SetCode(ptrace.StatusCodeError)
		sp.Status().SetMessage(hideTestText)
		ev := sp.Events().AppendEmpty()
		ev.SetName("exception")
		a := ev.Attributes()
		a.PutStr("exception.type", "ValueError")
		a.PutStr("exception.message", hideTestText)
		a.PutStr("exception.stacktrace", hideTestText)
		a.PutStr("detail", hideTestText)
		a.PutEmptyMap("payload").PutStr("note", hideTestText)
		a.PutInt("attempt", 2)
	})
	hideTestWalk(t, rs, true)
	if sp.Status().Message() != HiddenIO || sp.Status().Code() != ptrace.StatusCodeError {
		t.Errorf("status = %v %q", sp.Status().Code(), sp.Status().Message())
	}
	ev := sp.Events().At(0)
	for _, key := range []string{"exception.message", "exception.stacktrace", "detail", "payload"} {
		if got := hideTestGet(t, ev.Attributes(), key).AsString(); got != HiddenIO {
			t.Errorf("event %s = %q, want %q", key, got, HiddenIO)
		}
	}
	if ev.Name() != "exception" || hideTestGet(t, ev.Attributes(), "exception.type").Str() != "ValueError" ||
		hideTestGet(t, ev.Attributes(), "attempt").Int() != 2 {
		t.Error("the event's name, exception type or number changed")
	}

	// No message is not a hidden message.
	rs, sp = hideTestSpan(t, func(ptrace.ResourceSpans, ptrace.Span) {})
	hideTestWalk(t, rs, true)
	if sp.Status().Message() != "" {
		t.Errorf("an empty status message became %q", sp.Status().Message())
	}
}

// What the mode does not hide is still scanned, end-user ids and metadata
// included.
func TestHideIOStillScansTheRest(t *testing.T) {
	rs, sp := hideTestSpan(t, func(_ ptrace.ResourceSpans, sp ptrace.Span) {
		sp.SetName(tracesTestText())
		a := sp.Attributes()
		a.PutStr("input.value", tracesTestText())
		a.PutStr("user.id", tracesTestText())
		a.PutStr("user.metadata", tracesTestText())
		a.PutStr("gen_ai.request.model", tracesTestText())
		a.PutStr("gen_ai.voice.from_number", "extension 12")
		sp.Events().AppendEmpty().Attributes().PutStr("error.type", tracesTestText())
	})
	hideTestWalk(t, rs, true)
	if got := hideTestGet(t, sp.Attributes(), "input.value").Str(); got != HiddenIO {
		t.Errorf("input.value = %q, want %q", got, HiddenIO)
	}
	tracesAssertScrubbed(t, "span name", sp.Name())
	for _, key := range []string{"user.id", "user.metadata", "gen_ai.request.model"} {
		tracesAssertScrubbed(t, key, hideTestGet(t, sp.Attributes(), key).Str())
	}
	tracesAssertScrubbed(t, "event error.type", hideTestGet(t, sp.Events().At(0).Attributes(), "error.type").Str())
	if got := hideTestGet(t, sp.Attributes(), "gen_ai.voice.from_number").Str(); got != "<PHONE_NUMBER>" {
		t.Errorf("gen_ai.voice.from_number = %q", got)
	}
}

// Without the mode, content without personal data is stored as sent.
func TestDefaultModeKeepsContentWithoutPersonalData(t *testing.T) {
	fill := func(_ ptrace.ResourceSpans, sp ptrace.Span) {
		sp.Attributes().PutStr("input.value", hideTestText)
		sp.Attributes().PutStr("agent.state", `{"messages":"`+hideTestText+`"}`)
		sp.Status().SetMessage(hideTestText)
		sp.Events().AppendEmpty().Attributes().PutStr("exception.message", hideTestText)
	}
	rs, _ := hideTestSpan(t, fill)
	want := hideTestJSON(t, rs)
	hideTestWalk(t, rs, false)
	if got := hideTestJSON(t, rs); got != want {
		t.Errorf("the default mode changed content without personal data:\n%s", got)
	}
}

func TestHideIOIsIdempotent(t *testing.T) {
	rs := tracesTestResource()
	hideTestWalk(t, rs, true)
	first := hideTestJSON(t, rs)
	hideTestWalk(t, rs, true)
	if second := hideTestJSON(t, rs); second != first {
		t.Error("a second walk changed the result")
	}
	if strings.Contains(first, `"input.value","value":{"stringValue":"use key <API_KEY> now"}`) {
		t.Error("input.value was scanned instead of hidden")
	}
}

// Values nested deeper than the walk follows are hidden, not kept.
func TestHideIOHidesPastTheDepthLimit(t *testing.T) {
	rs, sp := hideTestSpan(t, func(_ ptrace.ResourceSpans, sp ptrace.Span) {
		m := sp.Attributes().PutEmptyMap("agent.tree")
		for i := 0; i < valueMaxDepth+5; i++ {
			m = m.PutEmptyMap("n")
		}
		m.PutStr("content", hideTestText)
		sp.Attributes().PutStr("agent.tree_text", strings.Repeat(`{"n":`, valueMaxDepth+5)+
			`{"content":"`+hideTestText+`"}`+strings.Repeat("}", valueMaxDepth+5))
	})
	hideTestWalk(t, rs, true)
	for _, key := range []string{"agent.tree", "agent.tree_text"} {
		if strings.Contains(hideTestGet(t, sp.Attributes(), key).AsString(), "blue") {
			t.Errorf("%s kept text past the depth limit", key)
		}
	}
}
