package piiscrub

import (
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/ptrace"
)

// tracesTestSecret matches the in-repo API key recognizer, so the expected
// token does not depend on any Presidio built-in.
const tracesTestSecret = "sk-live-abcdefghij0123456789XY"

func tracesTestText() string { return "use key " + tracesTestSecret + " now" }

func tracesAssertScrubbed(t *testing.T, where, got string) {
	t.Helper()
	if strings.Contains(got, tracesTestSecret) || !strings.Contains(got, "<API_KEY>") {
		t.Errorf("%s = %q, want the key replaced by <API_KEY>", where, got)
	}
}

func tracesAssertRaw(t *testing.T, where, got string) {
	t.Helper()
	if got != tracesTestText() {
		t.Errorf("%s = %q, want it unchanged", where, got)
	}
}

func tracesTestResource() ptrace.ResourceSpans {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	res := rs.Resource().Attributes()
	res.PutStr("fi.project_id", "11111111-2222-4333-8444-555555555555")
	res.PutStr("raw.input", tracesTestText())
	res.PutStr("service.name", tracesTestText())
	for s := 0; s < 2; s++ {
		ss := rs.ScopeSpans().AppendEmpty()
		ss.Scope().Attributes().PutStr("input.value", tracesTestText())
		for i := 0; i < 2; i++ {
			sp := ss.Spans().AppendEmpty()
			sp.SetName(tracesTestText())
			sp.Attributes().PutStr("input.value", tracesTestText())
			sp.Attributes().PutStr("span.output", tracesTestText())
			sp.Attributes().PutStr("user.id", tracesTestText())
			sp.Attributes().PutStr("gen_ai.request.model", tracesTestText())
			sp.Status().SetCode(ptrace.StatusCodeError)
			sp.Status().SetMessage(tracesTestText())
			ev := sp.Events().AppendEmpty()
			ev.SetName(tracesTestText())
			ev.Attributes().PutStr("exception.message", tracesTestText())
			ev.Attributes().PutStr("error.type", tracesTestText())
		}
	}
	return rs
}

func TestScrubResourceSpansWalksContentStatusAndEvents(t *testing.T) {
	rs := tracesTestResource()
	n, err := ScrubResourceSpans(rs, NewCache())
	if err != nil {
		t.Fatalf("ScrubResourceSpans: %v", err)
	}
	if n != 4 {
		t.Fatalf("spans walked = %d, want 4", n)
	}

	res := rs.Resource().Attributes()
	got, _ := res.Get("raw.input")
	tracesAssertScrubbed(t, "resource raw.input", got.Str())
	got, _ = res.Get("service.name")
	tracesAssertRaw(t, "resource service.name", got.Str())
	got, _ = res.Get("fi.project_id")
	if got.Str() != "11111111-2222-4333-8444-555555555555" {
		t.Errorf("fi.project_id changed: %q", got.Str())
	}

	for s := 0; s < rs.ScopeSpans().Len(); s++ {
		ss := rs.ScopeSpans().At(s)
		got, _ = ss.Scope().Attributes().Get("input.value")
		tracesAssertRaw(t, "scope input.value", got.Str())
		for i := 0; i < ss.Spans().Len(); i++ {
			sp := ss.Spans().At(i)
			tracesAssertRaw(t, "span name", sp.Name())
			for _, key := range []string{"input.value", "span.output"} {
				got, _ = sp.Attributes().Get(key)
				tracesAssertScrubbed(t, "span "+key, got.Str())
			}
			for _, key := range []string{"user.id", "gen_ai.request.model"} {
				got, _ = sp.Attributes().Get(key)
				tracesAssertRaw(t, "span "+key, got.Str())
			}
			tracesAssertScrubbed(t, "status message", sp.Status().Message())
			if sp.Status().Code() != ptrace.StatusCodeError {
				t.Errorf("status code changed: %v", sp.Status().Code())
			}
			ev := sp.Events().At(0)
			tracesAssertRaw(t, "event name", ev.Name())
			for _, key := range []string{"exception.message", "error.type"} {
				got, _ = ev.Attributes().Get(key)
				tracesAssertScrubbed(t, "event "+key, got.Str())
			}
		}
	}
}

func TestScrubResourceSpansIsIdempotent(t *testing.T) {
	rs := tracesTestResource()
	if _, err := ScrubResourceSpans(rs, NewCache()); err != nil {
		t.Fatal(err)
	}
	first := ptrace.NewTraces()
	rs.CopyTo(first.ResourceSpans().AppendEmpty())
	if _, err := ScrubResourceSpans(rs, NewCache()); err != nil {
		t.Fatal(err)
	}
	second := ptrace.NewTraces()
	rs.CopyTo(second.ResourceSpans().AppendEmpty())
	a, err := (&ptrace.JSONMarshaler{}).MarshalTraces(first)
	if err != nil {
		t.Fatal(err)
	}
	b, err := (&ptrace.JSONMarshaler{}).MarshalTraces(second)
	if err != nil {
		t.Fatal(err)
	}
	if string(a) != string(b) {
		t.Fatalf("a second scrub changed the output:\n%s\n%s", a, b)
	}
}

func TestScrubResourceSpansCountsNewUnscannableValues(t *testing.T) {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	// Sent as this text by the client: not counted.
	rs.Resource().Attributes().PutStr("user.id", UnscannableValue)
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.Status().SetMessage("bad \xff\xfe text")
	sp.Attributes().PutStr("input.value", "bad \xff text")
	st, err := ScrubResourceSpansWithStats(rs, NewCache())
	if err != nil {
		t.Fatal(err)
	}
	if st.Spans != 1 {
		t.Fatalf("spans = %d, want 1", st.Spans)
	}
	if sp.Status().Message() != UnscannableValue {
		t.Fatalf("invalid UTF-8 status message = %q, want %q", sp.Status().Message(), UnscannableValue)
	}
	got, _ := sp.Attributes().Get("input.value")
	if got.Str() != UnscannableValue {
		t.Fatalf("invalid UTF-8 content value = %q, want %q", got.Str(), UnscannableValue)
	}
	if st.Unscannable != 2 {
		t.Fatalf("unscannable = %d, want 2", st.Unscannable)
	}
}

func TestStatusMessageValueRules(t *testing.T) {
	for _, tc := range []struct{ name, text, want string }{
		{"escaped leaf", `[{"content":"` + valueTestEscapedAddress + `"}]`, `[{"content": "<EMAIL_ADDRESS>"}]`},
		{"media payload", "data:audio/wav;base64,4111111111111111", "data:audio/wav;base64,4111111111111111"},
		{"repeated key", `{"a":1,"a":2}`, `{"a": 2}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
			status := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Status()
			status.SetMessage(tc.text)
			if _, err := ScrubResourceSpans(rs, NewCache()); err != nil {
				t.Fatal("resource walk failed")
			}
			if status.Message() != tc.want {
				t.Fatal("status message did not follow content value rules")
			}
		})
	}
}

func TestResourceStatsCountNestedMasksOnce(t *testing.T) {
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.Status().SetMessage(`["\ud800", "\udfff"]`)
	m := sp.Attributes().PutEmptyMap("input.value")
	m.PutStr(UnscannableValue, UnscannableValue)
	m.PutStr("\xff", "\xff") // a new key mask, even though it needs a suffix
	sp.Events().AppendEmpty().Attributes().PutEmptyBytes("detail").FromRaw([]byte{0xff})
	for i, want := range []int{5, 0} {
		st, err := ScrubResourceSpansWithStats(rs, NewCache())
		if err != nil || st.Unscannable != want {
			t.Fatalf("pass %d: got %d new masks, want %d", i+1, st.Unscannable, want)
		}
	}
}

func TestScrubResourceSpansEmpty(t *testing.T) {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	st, err := ScrubResourceSpansWithStats(rs, NewCache())
	if err != nil || st.Spans != 0 || st.Unscannable != 0 {
		t.Fatalf("empty resource: %+v, %v", st, err)
	}
}

func TestScrubResourceSpansLeavesEmptyStatusMessage(t *testing.T) {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.Status().SetCode(ptrace.StatusCodeOk)
	if _, err := ScrubResourceSpans(rs, NewCache()); err != nil {
		t.Fatal(err)
	}
	if sp.Status().Message() != "" || sp.Status().Code() != ptrace.StatusCodeOk {
		t.Fatalf("status = %q %v", sp.Status().Message(), sp.Status().Code())
	}
}
