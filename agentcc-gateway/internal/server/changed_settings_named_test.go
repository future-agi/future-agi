package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A model that thinks less or more than it was asked to, and a history of tool calls that
// goes out as text, are named in the header, as a setting is that gets lost.
func TestTheAnswerNamesWhatWasChangedForTheModel(t *testing.T) {
	answers := &dialectUpstream{reply: "the answer"}
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/converse") {
			_, _ = io.WriteString(w, upInt2Body(upInt2Adapters[6], ""))
			return
		}
		answers.ServeHTTP(w, r)
	}))
	defer up.Close()
	srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{}, nil, func(c *config.Config) {
		c.Providers["google"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "gemini", Models: []string{"gemini-4-hydrogen", "gemini-3.7-flash", "gemini-9-flash", "gemini-2.5-flash-lite"}}
		c.Providers["amazon"] = config.ProviderConfig{BaseURL: up.URL, APIFormat: "bedrock", AWSAccessKeyID: "SYNTHETIC", AWSSecretAccessKey: "synthetic", AWSRegion: "us-east-1", Models: []string{"us.anthropic.claude-sonnet-5-5"}}
	})
	defer srv.asyncWorker.Stop()
	const (
		history = `{"role":"user","content":"Weather?"},{"role":"assistant","content":null,"tool_calls":[{"id":"c1","type":"function","function":{"name":"look","arguments":"{}"}}]},{"role":"tool","tool_call_id":"c1","content":"21 C"}`
		tools   = `,"tools":[{"type":"function","function":{"name":"look","parameters":{"type":"object","properties":{}}}}]`
		hi      = `{"role":"user","content":"hi"}`
	)
	for _, tc := range []struct{ path, model, messages, rest, want string }{
		{"/v1/chat/completions", "gemini-4-hydrogen", hi, `,"reasoning_effort":"none"`, "reasoning_effort_unsupported"},
		{"/v1/chat/completions", "gemini-4-hydrogen", hi, `,"reasoning_effort":"max","stream":true`, "reasoning_effort_unsupported"},
		{"/v1/chat/completions", "gemini-4-hydrogen", hi, `,"reasoning_effort":"low"`, ""},
		{"/v1/chat/completions", "gemini-3.7-flash", hi, `,"reasoning_effort":"xhigh"`, "reasoning_effort_unsupported"},
		{"/v1/chat/completions", "gemini-9-flash", hi, `,"reasoning_effort":"xhigh"`, ""},
		{"/v1/chat/completions", "gemini-2.5-flash-lite", hi, `,"reasoning_effort":"none"`, ""},
		{"/v1/messages", "gemini-4-hydrogen", hi, `,"max_tokens":9,"thinking":{"type":"disabled"}`, "thinking"},
		{"/v1/chat/completions", "us.anthropic.claude-sonnet-5-5", history, ``, "tool_history_unsupported"},
		{"/v1/chat/completions", "us.anthropic.claude-sonnet-5-5", history, tools, ""},
		{"/v1/chat/completions", "us.anthropic.claude-sonnet-5-5", hi, ``, ""},
	} {
		w := policyRouteSend(srv, tc.path, `{"model":"`+tc.model+`","messages":[`+tc.messages+`]`+tc.rest+`}`, "")
		if got := w.Header().Get("x-agentcc-translation-drops"); w.Code != http.StatusOK || got != tc.want {
			t.Errorf("%s, %s with %s: the header is %q, want %q (HTTP %d: %.200s)", tc.path, tc.model, tc.rest, got, tc.want, w.Code, w.Body)
		}
	}
}
