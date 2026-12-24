package piiscrub

import (
	"crypto/sha256"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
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
			sp.Attributes().PutStr("llm.prompt.model", tracesTestText())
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
			tracesAssertScrubbed(t, "span name", sp.Name())
			for _, key := range []string{"input.value", "span.output", "user.id", "gen_ai.request.model"} {
				got, _ = sp.Attributes().Get(key)
				tracesAssertScrubbed(t, "span "+key, got.Str())
			}
			got, _ = sp.Attributes().Get("llm.prompt.model")
			tracesAssertRaw(t, "span llm.prompt.model", got.Str())
			tracesAssertScrubbed(t, "status message", sp.Status().Message())
			if sp.Status().Code() != ptrace.StatusCodeError {
				t.Errorf("status code changed: %v", sp.Status().Code())
			}
			ev := sp.Events().At(0)
			tracesAssertScrubbed(t, "event name", ev.Name())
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
		{"media payload", "data:audio/wav;base64,UklGRgAAAAFXQVZFAAA/4111111111111111", "data:audio/wav;base64,UklGRgAAAAFXQVZFAAA/4111111111111111"},
		{"mismatched media payload", "data:audio/wav;base64,4111111111111111", "data:audio/wav;base64,<CREDIT_CARD>"},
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

// A flattened metadata name can carry an address followed by more name
// segments. The address ends at a '.' segment boundary; with no listed
// suffix there, it runs to the first rune a domain label cannot hold.
func TestFlattenedMetadataNameEndsEmailAtSegment(t *testing.T) {
	for _, tc := range []struct{ name, want string }{
		{"user.metadata.alice@example.com.is_primary", "user.metadata.<EMAIL_ADDRESS>.is_primary"},
		{"user.metadata.alice@example.co.uk.is_primary", "user.metadata.<EMAIL_ADDRESS>.is_primary"},
		{"user.metadata.alice@mail.corp-zz.is_primary", "user.metadata.<EMAIL_ADDRESS>_primary"},
		{"user.metadata.alice@mail.corp-zz", "user.metadata.<EMAIL_ADDRESS>"},
		{"user.metadata.app.version", "user.metadata.app.version"},
	} {
		for _, keyed := range []bool{false, true} {
			rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
			attrs := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
			attrs.PutBool(tc.name, true)
			// The same text as a content value keeps the whole-address rule.
			value := strings.TrimPrefix(tc.name, "user.metadata.")
			attrs.PutStr("user.metadata.note", value)
			c := NewCache()
			if keyed {
				// Metadata is content: its names keep plain tokens.
				c.sign = NewIDTokenSigner(sha256.Sum256([]byte("synthetic project key")))
			}
			if _, err := ScrubResourceSpans(rs, c); err != nil {
				t.Fatal(err)
			}
			got, ok := attrs.Get(tc.want)
			_, kept := attrs.Get(tc.name)
			if !ok || !got.Bool() || attrs.Len() != 2 || (kept && tc.want != tc.name) {
				t.Errorf("%s (keyed=%t): want the name %s", tc.name, keyed, tc.want)
			}
			if note, _ := attrs.Get("user.metadata.note"); note.Str() != value {
				t.Errorf("%s: the content value changed to %q", tc.name, note.Str())
			}
		}
	}
}

// A decoded attribute map can repeat user.id.type. When the occurrences
// disagree, the span keeps no end-user ID attributes and the drop is counted.
func TestRepeatedUserIDTypeMustAgree(t *testing.T) {
	kv := func(k, v string) string { return `{"key":"` + k + `","value":{"stringValue":"` + v + `"}}` }
	for _, tc := range []struct {
		name    string
		types   []string
		want    string // stored user.id, or "" when the identity is dropped
		dropped int
	}{
		{"declared phone first", []string{"phone", "custom"}, "", 1},
		{"declared phone last", []string{"custom", "phone"}, "", 1},
		{"agreeing types", []string{"phone", "phone"}, "<PHONE_NUMBER>", 0},
	} {
		attrs := kv("user.id", "14155550100") + "," + kv("user.id.hash", "reader@example.org")
		for _, typ := range tc.types {
			attrs += "," + kv("user.id.type", typ)
		}
		doc := `{"resourceSpans":[{"scopeSpans":[{"spans":[{"attributes":[` + attrs + `]}]}]}]}`
		td, err := (&ptrace.JSONUnmarshaler{}).UnmarshalTraces([]byte(doc))
		if err != nil {
			t.Fatal(err)
		}
		rs := td.ResourceSpans().At(0)
		span := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
		repeats := 0
		span.Range(func(k string, _ pcommon.Value) bool {
			if k == "user.id.type" {
				repeats++
			}
			return true
		})
		if repeats != len(tc.types) {
			t.Fatal("the decoder did not keep the repeated key")
		}
		st, err := ScrubResourceSpansWithStats(rs, NewCache())
		if err != nil {
			t.Fatal(err)
		}
		id, hasID := span.Get("user.id")
		_, hasHash := span.Get("user.id.hash")
		if st.DroppedIdentities != tc.dropped || hasID != (tc.want != "") || hasHash != (tc.want != "") || (hasID && id.Str() != tc.want) {
			t.Errorf("%s: dropped %d identities, user.id present=%t", tc.name, st.DroppedIdentities, hasID)
		}
	}
}

func TestScanDemandCountsWhatTheWalkScans(t *testing.T) {
	cases := []struct {
		name  string
		build func(rs ptrace.ResourceSpans, sp ptrace.Span)
		want  int
	}{
		{"unselected attributes and top-level names", func(rs ptrace.ResourceSpans, sp ptrace.Span) {
			rs.Resource().Attributes().PutStr("service.name", "checkout")
			sp.Attributes().PutStr("http.url", "https://example.org/")
		}, 0},
		{"span content text", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutStr("input.value", "hello")
		}, 5},
		{"whole-value keys", func(rs ptrace.ResourceSpans, sp ptrace.Span) {
			rs.Resource().Attributes().PutStr("user.metadata", "hi")
			sp.Attributes().PutStr("gen_ai.request.model", "gpt-4o")
			sp.Attributes().PutStr("Langfuse.Observation.Model.Name", "abc")
			sp.Attributes().PutEmptySlice("tag.tags").AppendEmpty().SetStr("vip")
			sp.Attributes().PutStr("llm.prompt.model", "unselected")
			sp.Attributes().PutStr("langfuse.observation.modelx", "unselected too")
		}, len("hi") + len("gpt-4o") + len("abc") + len("vip")},
		{"resource content text", func(rs ptrace.ResourceSpans, _ ptrace.Span) {
			rs.Resource().Attributes().PutStr("raw.input", "hello")
		}, 5},
		{"nested map keys", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutEmptyMap("input.value").PutStr("ab", "cde")
		}, 5},
		{"scanned and unscanned integers", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			list := sp.Attributes().PutEmptySlice("output.value")
			list.AppendEmpty().SetInt(20_000_000_000)    // eleven digits
			list.AppendEmpty().SetInt(1_700_000_000_000) // epoch milliseconds
			list.AppendEmpty().SetInt(42)
		}, 11},
		{"end-user ids and content have separate scan results", func(rs ptrace.ResourceSpans, sp ptrace.Span) {
			rs.Resource().Attributes().PutStr("langfuse.user.id", "hello")
			sp.Attributes().PutStr("user.id", "hello")
			sp.Attributes().PutStr("user.metadata", "hello")
			sp.Attributes().PutInt("user.id.hash", 42)
		}, 5 + 5 + 2},
		{"metadata names and ID phone modes", func(rs ptrace.ResourceSpans, sp ptrace.Span) {
			rs.Resource().Attributes().PutInt("user.id", 12345678)
			sp.Attributes().PutStr("user.id.type", "phone")
			sp.Attributes().PutDouble("user.id", 12345678)
			leaves := sp.Attributes().PutEmptySlice("user.id.hash")
			leaves.AppendEmpty().SetDouble(87654321) // too short inside a structured ID
			leaves.AppendEmpty().SetInt(1_700_000_000_000)
			leaves.AppendEmpty().SetDouble(14155550100)
			sp.Attributes().PutStr("user.metadata.12345678", "")
		}, 3*len("12345678") + len("14155550100")},
		// The walk scans the top-level keys of a user.metadata map as it scans
		// flattened suffixes, and deeper keys as content.
		{"nested metadata names", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutStr("user.metadata.ab", "")
			sp.Attributes().PutEmptyMap("user.metadata").PutEmptyMap("ab").PutStr("cd", "")
		}, len("ab") + len("cd")},
		{"call number", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutStr("gen_ai.voice.from_number", "+1 202 555 0142")
		}, 0},
		{"media data URI header", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutStr("input.value", "data:image/png;base64,iVBORw0KGgo=")
		}, len("data:image/png;base64")},
		{"invalid UTF-8", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutStr("input.value", "\xff\xfe")
		}, 0},
		{"over-long text", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutStr("input.value", strings.Repeat("a", ScanTextMaxRunes+1))
		}, 0},
		{"over-long JSON array", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutStr("input.value", " ["+strings.Repeat(" ", ScanTextMaxRunes)+"]")
		}, ScanTextMaxRunes + 3},
		{"bytes", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutEmptyBytes("input.value").FromRaw([]byte("abc"))
		}, 3},
		{"status message and event attributes", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Status().SetMessage("boom")
			sp.Events().AppendEmpty().Attributes().PutStr("error.type", "oops")
		}, 8},
		// The cache answers a repeat without scanning it.
		{"repeated text", func(rs ptrace.ResourceSpans, sp ptrace.Span) {
			rs.Resource().Attributes().PutStr("raw.input", "hello")
			sp.Attributes().PutStr("input.value", "hello")
			sp.Attributes().PutEmptyBytes("output.value").FromRaw([]byte("hello"))
			sp.Status().SetMessage("hello")
			sp.Events().AppendEmpty().Attributes().PutStr("error.type", "hello")
		}, 5},
		{"repeated keys, numbers and media headers", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutEmptyMap("input.value").PutStr("ab", "x")
			list := sp.Attributes().PutEmptySlice("output.value")
			list.AppendEmpty().SetEmptyMap().PutStr("ab", "y")
			list.AppendEmpty().SetInt(20_000_000_000)
			list.AppendEmpty().SetInt(20_000_000_000)
			list.AppendEmpty().SetStr("data:image/png;base64,iVBORw0KGgoAAAAA")
			list.AppendEmpty().SetStr("data:image/png;base64,iVBORw0KGgoAAAAB")
		}, len("ab") + len("x") + len("y") + 11 + len("data:image/png;base64")},
		{"repeated JSON document", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutStr("input.value", `{"a":1}`)
			sp.Attributes().PutStr("output.value", `{"a":1}`)
		}, len(`{"a":1}`)},
		{"over-long nested key", func(_ ptrace.ResourceSpans, sp ptrace.Span) {
			sp.Attributes().PutEmptyMap("input.value").PutStr(strings.Repeat("k", ScanTextMaxRunes+1), "ab")
		}, 2},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			td := ptrace.NewTraces()
			rs := td.ResourceSpans().AppendEmpty()
			sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
			tc.build(rs, sp)
			if got := ScanDemand(rs); got != tc.want {
				t.Fatalf("ScanDemand = %d, want %d", got, tc.want)
			}
		})
	}
}

func TestProjectDemandCountsRepeatsOnceAcrossGroups(t *testing.T) {
	td := ptrace.NewTraces()
	var groups []ptrace.ResourceSpans
	for range 2 {
		rs := td.ResourceSpans().AppendEmpty()
		rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes().PutStr("input.value", "hello")
		groups = append(groups, rs)
	}
	var d ProjectDemand
	if a, b := d.Add(groups[0]), d.Add(groups[1]); a != 5 || b != 0 {
		t.Fatalf("project demand per group = %d, %d, want 5, 0", a, b)
	}
	if got := ScanDemand(groups[1]); got != 5 {
		t.Fatalf("ScanDemand of a group alone = %d, want 5", got)
	}

	// Once the cache limits are reached, the cache scans a repeat again.
	full := ProjectDemand{entries: maxCacheEntries}
	if a, b := full.Add(groups[0]), full.Add(groups[1]); a != 5 || b != 5 {
		t.Fatalf("demand past the cache limits = %d, %d, want 5, 5", a, b)
	}
}
