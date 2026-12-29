package clickhouse25exporter

import (
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

func nativeRunnerSpan(scopeName, scopeVersion string) ptrace.Traces {
	td := contentSpan(func(attrs pcommon.Map) {
		attrs.PutStr("gen_ai.operation.name", "invoke_agent")
		attrs.PutStr("gen_ai.request.model", "claude-test")
		attrs.PutStr("gen_ai.conversation.id", "native-session")
	})
	rs := td.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("fi.project_id", orProjectID)
	rs.ScopeSpans().At(0).Scope().SetName(scopeName)
	rs.ScopeSpans().At(0).Scope().SetVersion(scopeVersion)
	return td
}

func TestUnqualifiedNativeProducerUsesConversationSessionWithoutProfile(t *testing.T) {
	wantSession := detid.TraceSessionID(orProjectID, "native-session").String()
	for _, scope := range [][2]string{{"", ""}, {"ordinary", "13.3.0"}, {"com.anthropic.sdk.csharp", "13.3.1"}} {
		t.Run(scope[0]+"/"+scope[1], func(t *testing.T) {
			row := convertOne(t, nativeRunnerSpan(scope[0], scope[1]))
			if row["trace_session_id"] != wantSession {
				t.Fatalf("generic OTel gen_ai.conversation.id must map to session, got=%v want=%s", row["trace_session_id"], wantSession)
			}
			attrsStr, _ := row["attrs_string"].(map[string]string)
			if attrsStr["fi.normalization.profile"] != "" {
				t.Fatalf("unqualified producer must not gain a normalization profile, got=%q", attrsStr["fi.normalization.profile"])
			}
		})
	}
}

func TestQualifiedNativeProducerUsesConversationSession(t *testing.T) {
	wantSession := detid.TraceSessionID(orProjectID, "native-session").String()
	for _, version := range []string{"12.56.0", "13.3.0"} {
		t.Run(version, func(t *testing.T) {
			row := convertOne(t, nativeRunnerSpan("com.anthropic.sdk.csharp", version))
			if row["trace_session_id"] != wantSession || row["observation_type"] != "agent" {
				t.Fatalf("qualified runner must be an agent in the conversation session, session=%v want=%s kind=%v", row["trace_session_id"], wantSession, row["observation_type"])
			}
		})
	}
}
