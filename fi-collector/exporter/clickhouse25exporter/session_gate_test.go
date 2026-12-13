package clickhouse25exporter

import (
	"context"
	"math"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// The session gate: a present session.id that is "", an int or double 0,
// false, or a valueless attribute means no session. The span's
// trace_session_id column, the curated trace_sessions row and the traces
// session_id all read the one spanIdentity, so each case asserts all three.

// buildSessionSpan builds the root LLM span from buildOTLPSpan (no
// project_type: the session half is not observe-gated) and lets the case set
// session.id with whatever value type it needs.
func buildSessionSpan(set func(a pcommon.Map)) ptrace.Traces {
	traces := buildOTLPSpan()
	set(traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes())
	return traces
}

type sessionCase struct {
	name string
	set  func(a pcommon.Map)
}

func TestSessionGate_NoSessionValues_NoSession(t *testing.T) {
	cases := []sessionCase{
		{"empty string", func(a pcommon.Map) { a.PutStr(attrSessionID, "") }},
		{"int zero", func(a pcommon.Map) { a.PutInt(attrSessionID, 0) }},
		{"double zero", func(a pcommon.Map) { a.PutDouble(attrSessionID, 0) }},
		{"double negative zero", func(a pcommon.Map) {
			a.PutDouble(attrSessionID, math.Copysign(0, -1))
		}},
		{"bool false", func(a pcommon.Map) { a.PutBool(attrSessionID, false) }},
		{"valueless", func(a pcommon.Map) { a.PutEmpty(attrSessionID) }},
		{"empty bytes", func(a pcommon.Map) { a.PutEmptyBytes(attrSessionID) }},
		{"empty slice", func(a pcommon.Map) { a.PutEmptySlice(attrSessionID) }},
		{"slice", func(a pcommon.Map) {
			a.PutEmptySlice(attrSessionID).AppendEmpty().SetStr("sess-123")
		}},
		{"map", func(a pcommon.Map) {
			a.PutEmptyMap(attrSessionID).PutStr("id", "sess-123")
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			rows, ids, err := ConvertWithIdentities(context.Background(), buildSessionSpan(c.set), nil)
			if err != nil {
				t.Fatal(err)
			}
			if len(rows) != 1 {
				t.Fatalf("rows=%d want 1", len(rows))
			}
			if rows[0]["trace_session_id"] != nil {
				t.Errorf("trace_session_id must be nil, got %#v", rows[0]["trace_session_id"])
			}
			if n := len(ids.Sessions()); n != 0 {
				t.Errorf("no trace_sessions row may be collected, got %d: %+v", n, ids.Sessions())
			}
			ts := ids.Traces()
			if len(ts) != 1 {
				t.Fatalf("root span must yield exactly 1 trace; got %d", len(ts))
			}
			if ts[0].SessionID != "" {
				t.Errorf("trace SessionID must be empty, got %q", ts[0].SessionID)
			}
		})
	}
}

func TestSessionGate_RealValues_Stamp(t *testing.T) {
	// Values outside the no-session set keep stamping exactly as before,
	// including the strings "0" and "false".
	cases := []sessionCase{
		{"normal id", func(a pcommon.Map) { a.PutStr(attrSessionID, "sess-123") }},
		{"string zero", func(a pcommon.Map) { a.PutStr(attrSessionID, "0") }},
		{"string false", func(a pcommon.Map) { a.PutStr(attrSessionID, "false") }},
		{"int non-zero", func(a pcommon.Map) { a.PutInt(attrSessionID, 42) }},
		{"double non-zero", func(a pcommon.Map) { a.PutDouble(attrSessionID, 1.5) }},
		{"bool true", func(a pcommon.Map) { a.PutBool(attrSessionID, true) }},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			traces := buildSessionSpan(c.set)
			v, ok := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).
				Attributes().Get(attrSessionID)
			if !ok {
				t.Fatal("session.id not set by the case")
			}
			name := v.AsString()
			want := detid.TraceSessionID(stampProject, name).String()

			rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
			if err != nil {
				t.Fatal(err)
			}
			if len(rows) != 1 {
				t.Fatalf("rows=%d want 1", len(rows))
			}
			if rows[0]["trace_session_id"] != want {
				t.Errorf("trace_session_id: got %#v want %s", rows[0]["trace_session_id"], want)
			}
			ss := ids.Sessions()
			if len(ss) != 1 {
				t.Fatalf("sessions=%d want 1", len(ss))
			}
			if ss[0].TraceSessionID != want || ss[0].ExternalSessionID != name || ss[0].ProjectID != stampProject {
				t.Errorf("session row mismatch: %+v (want id %s, name %q)", ss[0], want, name)
			}
			ts := ids.Traces()
			if len(ts) != 1 {
				t.Fatalf("root span must yield exactly 1 trace; got %d", len(ts))
			}
			if ts[0].SessionID != want {
				t.Errorf("trace SessionID: got %q want %s", ts[0].SessionID, want)
			}
		})
	}
}

func TestSessionGate_StringValuesKeepName(t *testing.T) {
	// Pin the exact external names for the string cases so a future change to
	// the gate cannot silently coerce "0" or "false" away.
	for _, name := range []string{"sess-123", "0", "false"} {
		traces := buildSessionSpan(func(a pcommon.Map) { a.PutStr(attrSessionID, name) })
		_, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
		if err != nil {
			t.Fatal(err)
		}
		ss := ids.Sessions()
		if len(ss) != 1 || ss[0].ExternalSessionID != name {
			t.Errorf("session.id %q: got sessions %+v", name, ss)
		}
	}
}
