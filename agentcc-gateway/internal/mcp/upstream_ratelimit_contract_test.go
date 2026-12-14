package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
)

// RL-04: the upstream_rate_limited denial the gateway emits (with and
// without a hint) is an mcp-denial-v1 Error, and the schema holds its hint to
// an integer 1..3600 with no other metadata.
func TestUpstreamRateLimitDenialMatchesContract(t *testing.T) {
	for _, retry := range []string{"17", "", "7200"} {
		t.Run("emitted/"+retry, func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if retry != "" {
					w.Header().Set("Retry-After", retry)
				}
				w.WriteHeader(http.StatusTooManyRequests)
			}))
			defer up.Close()
			tr := NewHTTPTransport(up.URL, AuthConfig{})
			defer tr.Close()
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			_, err := tr.Send(ctx, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall, Params: json.RawMessage(`{}`)})
			denial := upstreamFailure(&CallContext{}, "tool call failed", err)
			if denial.Code != ratelimit.Code {
				t.Fatalf("denial %+v", denial)
			}
			if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", denial.Object()); len(errs) > 0 {
				t.Fatalf("upstream_rate_limited breaks mcp-denial-v1: %v", errs)
			}
		})
	}
	valid := func(meta string) map[string]any {
		var m map[string]any
		_ = json.Unmarshal([]byte(fmt.Sprintf(`{"type":"rate_limit_error","code":%q,"message":%q,"param":null,"metadata":%s}`,
			ratelimit.Code, ratelimit.Message, meta)), &m)
		return m
	}
	for _, meta := range []string{`{"retry_after_s":0}`, `{"retry_after_s":3601}`, `{"retry_after_s":"17"}`, `{"retry_after_s":1.5}`, `{"vendor":"x"}`} {
		if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", valid(meta)); len(errs) == 0 {
			t.Errorf("schema accepts upstream_rate_limited metadata %s", meta)
		}
	}
	for _, meta := range []string{`{}`, `{"retry_after_s":1}`, `{"retry_after_s":3600}`} {
		if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", valid(meta)); len(errs) > 0 {
			t.Errorf("schema refuses upstream_rate_limited metadata %s: %v", meta, errs)
		}
	}
}
