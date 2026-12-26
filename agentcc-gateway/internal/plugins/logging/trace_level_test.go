package logging

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// traceLevel writes rec's request.trace line through the emitter's own
// writer and returns the level the line was logged at.
func traceLevel(t *testing.T, rec TraceRecord) string {
	t.Helper()
	logs := &lockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(prev)

	emitToLog(rec)

	for _, line := range logs.lines() {
		var m map[string]any
		if json.Unmarshal([]byte(line), &m) == nil && m["msg"] == "request.trace" {
			if got := m["status_code"]; got != float64(rec.StatusCode) {
				t.Fatalf("status_code = %v, want %d", got, rec.StatusCode)
			}
			level, _ := m["level"].(string)
			return level
		}
	}
	t.Fatalf("no request.trace line")
	return ""
}

// The request.trace line's level follows the request's outcome: INFO for a
// success, WARN for a 4xx (499 included) and ERROR for a 5xx or a timeout.
// The message name stays request.trace at every level.
func TestRequestTraceLevelFollowsStatus(t *testing.T) {
	cases := []struct {
		name    string
		status  int
		timeout bool
		want    string
	}{
		{"ok_200", http.StatusOK, false, "INFO"},
		{"no_status", 0, false, "INFO"},
		{"redirect_304", http.StatusNotModified, false, "INFO"},
		{"bad_request_400", http.StatusBadRequest, false, "WARN"},
		{"forbidden_403", http.StatusForbidden, false, "WARN"},
		{"rate_limited_429", http.StatusTooManyRequests, false, "WARN"},
		{"client_cancelled_499", models.StatusClientClosedRequest, false, "WARN"},
		{"timeout_408", http.StatusRequestTimeout, true, "ERROR"},
		{"internal_500", http.StatusInternalServerError, false, "ERROR"},
		{"bad_gateway_502", http.StatusBadGateway, false, "ERROR"},
		{"gateway_timeout_504", http.StatusGatewayTimeout, true, "ERROR"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rec := TraceRecord{RequestID: "req_" + tc.name, Timestamp: time.Now(), StatusCode: tc.status, Timeout: tc.timeout}
			if got := traceLevel(t, rec); got != tc.want {
				t.Fatalf("level = %q, want %q", got, tc.want)
			}
		})
	}
}

// The level is read from the record the plugin builds, so the gateway's own
// derivations hold: a timeout before the provider call (408 with the timeout
// flag), a provider the gateway could not reach (502) and a client that went
// away (499).
func TestRequestTraceLevelFromBuiltRecord(t *testing.T) {
	cases := []struct {
		name  string
		build func(rc *models.RequestContext)
		want  string
	}{
		{"success", func(rc *models.RequestContext) { rc.Response = &models.ChatCompletionResponse{} }, "INFO"},
		{"pre_provider_timeout", func(rc *models.RequestContext) { rc.Flags.Timeout = true }, "ERROR"},
		{"upstream_unreachable", func(rc *models.RequestContext) {
			rc.AddError(models.ErrUpstreamProvider(0, "dial tcp: connection refused"))
		}, "ERROR"},
		{"guardrail_block", func(rc *models.RequestContext) {
			rc.AddError(models.ErrGuardrailBlocked("guardrail_blocked", "blocked"))
		}, "WARN"},
		{"client_cancelled", func(rc *models.RequestContext) { rc.AddError(context.Canceled) }, "WARN"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.RequestID = "req_" + tc.name
			rc.StartTime = time.Now()
			rc.Model = "gpt-4o"
			rc.Provider = "openai"
			tc.build(rc)
			rec := buildRecord(rc, config.RequestLoggingConfig{Enabled: true})
			if got := traceLevel(t, rec); got != tc.want {
				t.Fatalf("status %d timeout %v: level = %q, want %q", rec.StatusCode, rec.Timeout, got, tc.want)
			}
		})
	}
}
