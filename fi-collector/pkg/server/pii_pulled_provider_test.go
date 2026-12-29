package server

import (
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// Spans of calls pulled from a voice provider. The backend's pull path
// (futureagi/tracer/utils/observability_provider.py) redacts a call with
// _scrub_pulled_call and exports it as one root span over OTLP, with nested
// values written by json.dumps. The collector then scans the content
// attributes of that span. The provider's payload (raw_log), its call log and
// the participant's number are redacted upstream only: the collector stores
// them as received.

// piiPulledTokens holds every token the upstream redaction writes.
const piiPulledTokens = "<EMAIL_ADDRESS>, <PHONE_NUMBER>, <CREDIT_CARD>, <SSN>, <IP_ADDRESS>, <IBAN_CODE>, <CRYPTO>, <API_KEY>, <DTMF>"

var piiPulledTransports = []string{"application/x-protobuf", "application/json", "grpc"}

// piiPulledAttr is a string attribute as exported and as it must be stored.
type piiPulledAttr struct{ key, sent, want string }

type piiPulledCall struct {
	provider string
	attrs    []piiPulledAttr
}

// piiPulledKept is an attribute that must be stored exactly as exported.
func piiPulledKept(key, value string) piiPulledAttr {
	return piiPulledAttr{key, value, value}
}

// asSent is the call with every attribute expected as exported.
func (c piiPulledCall) asSent() piiPulledCall {
	out := piiPulledCall{provider: c.provider}
	for _, a := range c.attrs {
		out.attrs = append(out.attrs, piiPulledKept(a.key, a.sent))
	}
	return out
}

// resent is the call exported again with the values the collector stored.
func (c piiPulledCall) resent() piiPulledCall {
	out := piiPulledCall{provider: c.provider}
	for _, a := range c.attrs {
		out.attrs = append(out.attrs, piiPulledKept(a.key, a.want))
	}
	return out
}

func (c piiPulledCall) spanName() string {
	return strings.ToUpper(c.provider[:1]) + c.provider[1:] + " Call Log"
}

// traces is the export of one pulled call.
func (c piiPulledCall) traces(project string) ptrace.Traces {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("project_name", project)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	rs.Resource().Attributes().PutStr("service.name", "fi-provider")
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetName(c.spanName())
	sp.SetTraceID([16]byte{0xca, 0x11})
	sp.SetSpanID([8]byte{0xca, 0x11})
	now := time.Now()
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(now.Add(-time.Minute)))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(now))
	sp.Status().SetCode(ptrace.StatusCodeOk)
	attrs := sp.Attributes()
	attrs.PutStr("gen_ai.span.kind", "CONVERSATION")
	attrs.PutStr("fi.span.kind", "CONVERSATION")
	attrs.PutStr("gen_ai.system", c.provider)
	for _, a := range c.attrs {
		attrs.PutStr(a.key, a.sent)
	}
	return td
}

// piiPulledStored reads a string attribute back from the column that holds it.
func piiPulledStored(row map[string]any, key string) (string, bool) {
	attrs, _ := row["attrs_string"].(map[string]string)
	if v, ok := attrs[key]; ok {
		return v, true
	}
	extra, _ := row["attributes_extra"].(map[string]any)
	v, ok := extra[key].(string)
	return v, ok
}

// piiPulledCheck exports the call to a project and checks its stored row. The
// project's setting decides whether the span is scanned.
func piiPulledCheck(t *testing.T, transport, project, projectID string, scrubbed int64, call piiPulledCall) map[string]any {
	t.Helper()
	s, resp := piiAcceptedExport(t, transport, call.traces(project), func(*Server) {})
	if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
		t.Fatalf("rejected spans = %d", n)
	}
	rows := piiRows(s)
	if len(rows) != 1 || len(rows[projectID]) != 1 {
		t.Fatalf("project rows = %d in %d projects, want one", len(rows[projectID]), len(rows))
	}
	row := rows[projectID][0]
	for _, a := range call.attrs {
		if got, ok := piiPulledStored(row, a.key); !ok || got != a.want {
			t.Errorf("%s: stored value is not the expected text (present: %t)", a.key, ok)
		}
		if a.key == "input.value" && row["input"] != a.want {
			t.Error("the input column does not hold the expected text")
		}
	}
	if row["name"] != call.spanName() || row["gen_ai_system"] != call.provider || row["observation_type"] != "conversation" {
		t.Error("the span name, provider or type changed")
	}
	if got := s.PIIScrubProjectStats(projectID); got.ScrubbedSpans != scrubbed || got.UnscannableValues != 0 {
		t.Errorf("stats = %+v, want %d scrubbed spans and no unscannable value", got, scrubbed)
	}
	return row
}

// piiPulledRawCalls hold content that reaches the collector unredacted.
func piiPulledRawCalls() []piiPulledCall {
	return []piiPulledCall{
		{"bland", []piiPulledAttr{
			{
				"input.value",
				`{"transcript": [{"role": "assistant", "message": "Hi there"}, {"role": "user", "message": "mail reader@example.org now"}]}`,
				`{"transcript": [{"role": "assistant", "message": "Hi there"}, {"role": "user", "message": "mail <EMAIL_ADDRESS> now"}]}`,
			},
			piiPulledKept("conversation.transcript.0.message.role", "assistant"),
			piiPulledKept("conversation.transcript.0.message.content", "Hi there"),
			piiPulledKept("conversation.transcript.1.message.role", "user"),
			{"conversation.transcript.1.message.content", "mail reader@example.org now", "mail <EMAIL_ADDRESS> now"},
		}},
		{"retell", []piiPulledAttr{
			{"conversation.transcript.1.message.content", "call 555-0100 now", "call <PHONE_NUMBER> now"},
			piiPulledKept("conversation.transcript.0.tool_calls.0.tool_call.function.name", "book_callback"),
			{
				"conversation.transcript.0.tool_calls.0.tool_call.function.arguments",
				`{"email": "reader@example.org", "guests": 2}`,
				`{"email": "<EMAIL_ADDRESS>", "guests": 2}`,
			},
		}},
		{"vapi", []piiPulledAttr{
			{"conversation.transcript.0.message.content", piiText(), "use key <API_KEY> now"},
		}},
	}
}

// A redacting project's pulled calls are redacted by the collector through
// every receiver, and exporting the stored values again changes nothing.
func TestPIIPulledProviderContentIsRedacted(t *testing.T) {
	for _, transport := range piiPulledTransports {
		for _, call := range piiPulledRawCalls() {
			t.Run(transport+"/"+call.provider, func(t *testing.T) {
				row := piiPulledCheck(t, transport, "pii-on", piiOnProject, 1, call)
				all := piiRowJSON(t, row)
				for _, raw := range []string{"reader@example.org", "555-0100", piiSecret} {
					if strings.Contains(all, raw) {
						t.Error("the stored row contains a test value")
					}
				}
				piiPulledCheck(t, transport, "pii-on", piiOnProject, 1, call.resent())
			})
		}
	}
}

// The project's setting controls the scan: the same calls are stored as sent
// for a project whose redaction is off.
func TestPIIPulledProviderOffProjectIsStoredAsSent(t *testing.T) {
	for _, transport := range piiPulledTransports {
		for _, call := range piiPulledRawCalls() {
			t.Run(transport+"/"+call.provider, func(t *testing.T) {
				piiPulledCheck(t, transport, "pii-off", piiOffProject, 0, call.asSent())
			})
		}
	}
}

// A call that was redacted upstream is stored byte for byte: its tokens, the
// spelling of its JSON, and the ids, times, recording URL and tenant line that
// the pull path keeps for the readers of the call.
func TestPIIPulledProviderKeepsUpstreamRedaction(t *testing.T) {
	calls := []piiPulledCall{
		{"bland", []piiPulledAttr{
			piiPulledKept("input.value", `{"transcript": [{"role": "user", "message": "`+piiPulledTokens+`"}]}`),
			piiPulledKept("conversation.transcript.0.message.content", piiPulledTokens),
			piiPulledKept("conversation.recording.mono.combined", "https://recordings.example/call-1.mp3"),
			piiPulledKept("call.participant_phone_number", "<PHONE_NUMBER>"),
			piiPulledKept("raw_log", `{"call_id": "call-1", "to": "<PHONE_NUMBER>", "from": "<PHONE_NUMBER>", "summary": "Caller left <EMAIL_ADDRESS>", "price": 0.09}`),
		}},
		{"retell", []piiPulledAttr{
			piiPulledKept("conversation.transcript.0.message.content", "Reach me at <EMAIL_ADDRESS> or <PHONE_NUMBER>"),
			piiPulledKept("conversation.transcript.1.message.content", piiscrub.UnscannableValue),
			piiPulledKept("conversation.transcript.0.tool_calls.0.tool_call.function.arguments", `{"email": "<EMAIL_ADDRESS>", "phone": "<PHONE_NUMBER>"}`),
			piiPulledKept("provider_transcript", `[{"role": "user", "content": "Reach me at <EMAIL_ADDRESS> or <PHONE_NUMBER>"}]`),
			piiPulledKept("conversation.provider_log.issues", `[{"at": 5.12, "level": "error", "message": "transfer to <EMAIL_ADDRESS> failed"}]`),
			piiPulledKept("raw_log", `{"call_id": "call-1", "start_timestamp": 1767261600000, "transcript_with_tool_calls": [{"role": "dtmf", "digit": "<DTMF>", "time_sec": 4.5}]}`),
		}},
		{"vapi", []piiPulledAttr{
			piiPulledKept("conversation.transcript.0.message.content", "User's Keypad Entry: <DTMF>"),
			piiPulledKept("fi.conversation.transcript", `[{"id": "turn-1", "role": "user", "content": "User's Keypad Entry: <DTMF>"}]`),
			piiPulledKept("call_logs", `[{"id": "log-1", "body": "<DTMF>", "attributes": {}, "payload": {"level": 30, "body": "<DTMF>"}}]`),
			piiPulledKept("call.participant_phone_number", "<PHONE_NUMBER>"),
			piiPulledKept("raw_log", `{"id": "call-1", "startedAt": "2026-01-01T10:00:01.000Z", "phoneNumber": {"id": "line-1", "number": "+14155550199"}, "customer": {"number": "<PHONE_NUMBER>", "email": "<EMAIL_ADDRESS>"}}`),
		}},
	}
	for _, transport := range piiPulledTransports {
		for _, call := range calls {
			t.Run(transport+"/"+call.provider, func(t *testing.T) {
				piiPulledCheck(t, transport, "pii-on", piiOnProject, 1, call)
			})
		}
	}
}

// Tokens written upstream neither shield nor merge with a value next to them:
// only the remaining value is replaced.
func TestPIIPulledProviderRedactsBesideUpstreamTokens(t *testing.T) {
	calls := []piiPulledCall{
		{"bland", []piiPulledAttr{
			{
				"input.value",
				`{"transcript": [{"role": "user", "message": "mail <EMAIL_ADDRESS> now"}, {"role": "user", "message": "call 555-0100 now"}]}`,
				`{"transcript": [{"role": "user", "message": "mail <EMAIL_ADDRESS> now"}, {"role": "user", "message": "call <PHONE_NUMBER> now"}]}`,
			},
			{"conversation.transcript.0.message.content", "mail <EMAIL_ADDRESS> or call 555-0100 now", "mail <EMAIL_ADDRESS> or call <PHONE_NUMBER> now"},
			piiPulledKept("call.participant_phone_number", "<PHONE_NUMBER>"),
		}},
		{"retell", []piiPulledAttr{
			{
				"conversation.transcript.0.tool_calls.0.tool_call.function.arguments",
				`{"phone": "<PHONE_NUMBER>", "email": "reader@example.org"}`,
				`{"phone": "<PHONE_NUMBER>", "email": "<EMAIL_ADDRESS>"}`,
			},
			{"conversation.transcript.1.message.content", "<DTMF> then " + piiText(), "<DTMF> then use key <API_KEY> now"},
		}},
	}
	for _, transport := range piiPulledTransports {
		for _, call := range calls {
			t.Run(transport+"/"+call.provider, func(t *testing.T) {
				piiPulledCheck(t, transport, "pii-on", piiOnProject, 1, call)
				piiPulledCheck(t, transport, "pii-on", piiOnProject, 1, call.resent())
			})
		}
	}
}
