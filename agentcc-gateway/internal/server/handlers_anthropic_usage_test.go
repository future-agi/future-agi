package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Native /v1/messages is priced from rc.Response, so it must count the
// prompt-cache writes and reads that input_tokens leaves out.
func TestApplyAnthropicUsageCountsPromptCache(t *testing.T) {
	const usage = `"usage":{"input_tokens":10,"cache_creation_input_tokens":100,"cache_read_input_tokens":900,"output_tokens":5}`

	rc := &models.RequestContext{Metadata: map[string]string{}}
	applyAnthropicUsage(rc, []byte(`{"model":"claude-sonnet-4-20250514",`+usage+`}`))
	checkPromptCacheUsage(t, "non-stream", rc)

	var scanner anthropicfmt.StreamUsageScanner
	scanner.Write([]byte("event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"model\":\"claude-sonnet-4-20250514\"," + usage + "}}\n\n" +
		"event: message_delta\ndata: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":5}}\n\n"))
	rc = &models.RequestContext{Metadata: map[string]string{}}
	applyAnthropicStreamUsage(rc, &scanner, 0)
	checkPromptCacheUsage(t, "stream", rc)
}

func checkPromptCacheUsage(t *testing.T, path string, rc *models.RequestContext) {
	t.Helper()
	if rc.Response == nil || rc.Response.Usage == nil {
		t.Fatalf("%s: no usage on rc.Response", path)
	}
	u := rc.Response.Usage
	if u.PromptTokens != 1010 || u.TotalTokens != 1015 || u.CachedTokens() != 900 {
		t.Errorf("%s: prompt=%d total=%d cached=%d, want 1010/1015/900", path, u.PromptTokens, u.TotalTokens, u.CachedTokens())
	}
	if got := rc.Metadata["input_tokens"]; got != "1010" {
		t.Errorf("%s: metadata input_tokens = %q, want 1010", path, got)
	}
}
