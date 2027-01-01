package server

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// hideIOText has nothing for a recognizer to find, so only the hide_io mode
// replaces it.
const hideIOText = "the blue heron waits by the river"

// hideIOTraces is one LLM span per project name, with the same content.
func hideIOTraces(names ...string) ptrace.Traces {
	td := ptrace.NewTraces()
	now := time.Now()
	for i, name := range names {
		rs := td.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr("project_name", name)
		sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
		sp.SetName("llm.call")
		sp.SetTraceID([16]byte{0xcc, byte(i + 1)})
		sp.SetSpanID([8]byte{0xdd, byte(i + 1)})
		sp.SetStartTimestamp(pcommon.NewTimestampFromTime(now))
		sp.SetEndTimestamp(pcommon.NewTimestampFromTime(now.Add(50 * time.Millisecond)))
		sp.Status().SetCode(ptrace.StatusCodeError)
		sp.Status().SetMessage(hideIOText)
		a := sp.Attributes()
		a.PutStr("fi.span.kind", "LLM")
		a.PutStr("gen_ai.request.model", "gpt-4o")
		a.PutInt("gen_ai.usage.input_tokens", 12)
		a.PutInt("gen_ai.usage.output_tokens", 34)
		a.PutStr("session.id", "session-a")
		a.PutStr("customer.tier", "gold")
		a.PutStr("input.value", hideIOText)
		a.PutStr("output.value", hideIOText)
		a.PutStr("llm.input_messages.0.message.role", "user")
		a.PutStr("llm.input_messages.0.message.content", hideIOText)
		a.PutEmptySlice("gen_ai.input.messages").AppendEmpty().SetEmptyMap().PutStr("content", hideIOText)
		a.PutStr("gen_ai.tool.call.arguments", `{"q":"`+hideIOText+`"}`)
		a.PutStr("agent.state", `{"step":3,"messages":[{"role":"user","content":"`+hideIOText+`"}]}`)
		ev := sp.Events().AppendEmpty()
		ev.SetName("exception")
		ev.SetTimestamp(pcommon.NewTimestampFromTime(now))
		ev.Attributes().PutStr("exception.type", "ValueError")
		ev.Attributes().PutStr("exception.message", hideIOText)
	}
	return td
}

// hideIOSettings answers pii-on with the hide_io mode, pii-second with the
// default mode and pii-off with redaction off.
func hideIOSettings(_ context.Context, _ string, _ *auth.ResolveResult, ids []string) map[string]auth.PIIReading {
	out := make(map[string]auth.PIIReading, len(ids))
	for _, id := range ids {
		out[id] = auth.PIIReading{
			State: auth.PIIFresh, Enabled: id != piiOffProject, HideIO: id == piiOnProject,
		}
	}
	return out
}

func hideIORow(t *testing.T, rows map[string][]map[string]any, project string) map[string]any {
	t.Helper()
	if len(rows[project]) != 1 {
		t.Fatalf("rows of %s = %d, want one", project, len(rows[project]))
	}
	return rows[project][0]
}

// The row of a hide_io project holds none of the content, whichever way it was
// sent, and keeps what describes the span. The other projects of the same
// request keep their own mode.
func TestPIIHideIORowsByTransport(t *testing.T) {
	for _, transport := range []string{"application/x-protobuf", "application/json", "grpc"} {
		t.Run(transport, func(t *testing.T) {
			s, resp := piiAcceptedExport(t, transport, hideIOTraces("pii-on", "pii-second", "pii-off"), func(s *Server) {
				s.pii.settings = hideIOSettings
			})
			if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
				t.Fatalf("rejected spans = %d", n)
			}
			rows := piiRows(s)

			row := hideIORow(t, rows, piiOnProject)
			if all := piiRowJSON(t, row); strings.Contains(all, "blue heron") {
				t.Fatalf("the hide_io project's row holds content: %s", all)
			}
			for _, column := range []string{"input", "output", "status_message"} {
				if row[column] != piiscrub.HiddenIO {
					t.Errorf("%s = %v, want %q", column, row[column], piiscrub.HiddenIO)
				}
			}
			for column, want := range map[string]any{
				"name": "llm.call", "status": "ERROR", "model": "gpt-4o", "observation_type": "llm",
				"prompt_tokens": int32(12), "completion_tokens": int32(34),
			} {
				if row[column] != want {
					t.Errorf("%s = %v, want %v", column, row[column], want)
				}
			}
			if row["trace_session_id"] == nil {
				t.Error("the session id was lost")
			}
			attrs, _ := row["attrs_string"].(map[string]string)
			if attrs["customer.tier"] != "gold" || attrs["llm.input_messages.0.message.role"] != "user" {
				t.Errorf("attrs_string = %v", attrs)
			}
			if state := attrs["agent.state"]; !strings.Contains(state, `"step":3`) || !strings.Contains(state, piiscrub.HiddenIO) {
				t.Errorf("agent.state = %q", state)
			}
			events, _ := row["span_events"].(string)
			if !strings.Contains(events, "ValueError") || !strings.Contains(events, piiscrub.HiddenIO) {
				t.Errorf("span_events = %q", events)
			}

			// None of the content is personal data, so the other two keep it.
			for _, project := range []string{piiSecondProject, piiOffProject} {
				row := hideIORow(t, rows, project)
				for _, column := range []string{"input", "output", "status_message"} {
					if row[column] != hideIOText {
						t.Errorf("%s: %s = %v, want it as sent", project, column, row[column])
					}
				}
			}
			if got := s.PIIScrubProjectStats(piiOnProject); got.ScrubbedSpans != 1 || got.UnscannableValues != 0 {
				t.Errorf("stats = %+v", got)
			}
		})
	}
}

// A setting that is on keeps its mode when it is stale or its refresh failed.
// A project that was last known to be off is scanned past the grace, not
// hidden: its mode was never on.
func TestPIIHideIOFollowsTheLastKnownSetting(t *testing.T) {
	for _, c := range []struct {
		name    string
		reading auth.PIIReading
		want    string
	}{
		{"stale", auth.PIIReading{State: auth.PIIStale, Enabled: true, HideIO: true, Age: time.Hour}, piiscrub.HiddenIO},
		{"refresh failed", auth.PIIReading{State: auth.PIIRefreshFailed, Enabled: true, HideIO: true, Age: time.Hour}, piiscrub.HiddenIO},
		{"off past the grace", auth.PIIReading{State: auth.PIIRefreshFailed, Age: time.Hour}, hideIOText},
	} {
		t.Run(c.name, func(t *testing.T) {
			s, _ := piiAcceptedExport(t, "application/json", hideIOTraces("pii-on"), func(s *Server) {
				s.pii.settings = func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading {
					return map[string]auth.PIIReading{piiOnProject: c.reading}
				}
			})
			if row := hideIORow(t, piiRows(s), piiOnProject); row["input"] != c.want {
				t.Errorf("input = %v, want %q", row["input"], c.want)
			}
		})
	}
}
