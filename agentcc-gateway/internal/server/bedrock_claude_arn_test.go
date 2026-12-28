package server

import (
	"fmt"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The ARN of a Claude's inference profile works with one tool call at a time, from
// chat and from /v1/messages, at an organization's own Bedrock entry.
func TestClaudeNamedByItsARNTakesOneCallAtATime(t *testing.T) {
	const id = "apac.anthropic.claude-sonnet-4-20250514-v1:0"
	const arn = "arn:aws:bedrock:ap-southeast-1:123456789012:inference-profile/" + id
	for path, body := range map[string]string{
		"/v1/chat/completions": `{"model":%q,"messages":[{"role":"user","content":"hi"}],"parallel_tool_calls":false,"tools":[{"type":"function","function":{"name":"look","parameters":{"type":"object"}}}]}`,
		"/v1/messages":         `{"model":%q,"max_tokens":16,"messages":[{"role":"user","content":"hi"}],"tool_choice":{"type":"auto","disable_parallel_tool_use":true},"tools":[{"name":"look","input_schema":{"type":"object"}}]}`,
	} {
		t.Run(path, func(t *testing.T) {
			g := newOKGateway(t, func(_ *config.Config, org *tenant.OrgConfig) {
				org.Providers["bedrock"].Models = []string{arn}
			})
			g.hosts["bedrock"].knows[id] = true
			w := g.send(t, path, "application/json", []byte(fmt.Sprintf(body, arn)))
			if seen, _ := g.hosts["bedrock"].calls(); w.Code != http.StatusOK || fmt.Sprint(seen) != "[/model/{id}/invoke "+id+"]" {
				t.Fatalf("-> %d after %q: %s", w.Code, seen, w.Body)
			}
		})
	}
}
