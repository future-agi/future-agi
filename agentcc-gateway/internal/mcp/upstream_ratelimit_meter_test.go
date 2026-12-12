package mcp

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
)

// RL-05: the tool-call meter record keeps the upstream's retry hint as
// retry_after_s (so persistence can store it), omits it when the upstream
// named none, and still validates against mcp-tool-call-v1.
func TestUpstreamRateLimitMeterRecordKeepsHint(t *testing.T) {
	for _, tc := range []struct {
		name, retry string
		want        int
	}{{"hint", "19", 19}, {"clamped", "7200", 3600}, {"none", "", 0}, {"malformed", "soon", 0}} {
		t.Run(tc.name, func(t *testing.T) {
			h := newMeterHarness(t)
			h.onHook(attribute("full"))
			normal := startMeterUpstream(t)
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var msg Message
				_ = json.NewDecoder(r.Body).Decode(&msg)
				if msg.Method != MethodToolsCall {
					raw, _ := json.Marshal(msg)
					r2 := r.Clone(r.Context())
					r2.Body = io.NopCloser(strings.NewReader(string(raw)))
					normal.Config.Handler.ServeHTTP(w, r2)
					return
				}
				if tc.retry != "" {
					w.Header().Set("Retry-After", tc.retry)
				}
				w.WriteHeader(http.StatusTooManyRequests)
			}))
			defer up.Close()
			client := NewClient(ClientConfig{ServerID: "limited", URL: up.URL, TransportType: "http"})
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if err := client.Connect(ctx); err != nil {
				t.Fatal(err)
			}
			defer client.Close()
			h.s.RegisterClient(client)
			h.call(t, "limited_ok", nil)
			rec := h.sink.only(t)
			if rec.ErrorCode != "upstream_rate_limited" {
				t.Fatalf("record: %+v", rec)
			}
			wire := wireRecord(t, rec)
			got, present := wire["retry_after_s"]
			switch {
			case tc.want == 0 && present:
				t.Errorf("retry_after_s %v present without a usable hint", got)
			case tc.want != 0 && got != float64(tc.want):
				t.Errorf("retry_after_s = %v (present %v), want %d", got, present, tc.want)
			}
			assertGolden(t, rec)
		})
	}
}

// RL-05: mcp-tool-call-v1 publishes retry_after_s as an optional integer
// 1..3600.
func TestToolCallSchemaRetryAfter(t *testing.T) {
	schema := schematest.ReadExample(t, "mcp-tool-call-v1.schema.json")
	props, _ := schema["properties"].(map[string]any)
	field, ok := props["retry_after_s"].(map[string]any)
	if !ok {
		t.Fatal("mcp-tool-call-v1 has no retry_after_s")
	}
	if field["type"] != "integer" || field["minimum"] != float64(1) || field["maximum"] != float64(3600) {
		t.Errorf("retry_after_s = %v, want integer 1..3600", field)
	}
	for _, r := range schema["required"].([]any) {
		if r == "retry_after_s" {
			t.Error("retry_after_s must be optional")
		}
	}
}
