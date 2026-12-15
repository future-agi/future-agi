package server

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
)

func TestTelemetryDropsEndpointRequiresAdminAuthAndReportsCounters(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	srv.SetTelemetryDropSources(
		func() int64 { return 7 },
		func() int64 { return 19 },
	)

	unauth := serveRouteTest(srv, http.MethodGet, "/-/telemetry-drops", "")
	if unauth.Code != http.StatusUnauthorized {
		t.Fatalf("unauth GET /-/telemetry-drops = %d, want 401", unauth.Code)
	}

	cust := serveRouteTest(srv, http.MethodGet, "/-/telemetry-drops", routeTestKey)
	if cust.Code != http.StatusUnauthorized {
		t.Fatalf("customer-key GET /-/telemetry-drops = %d, want 401", cust.Code)
	}

	ok := serveRouteTest(srv, http.MethodGet, "/-/telemetry-drops", routeTestAdminToken)
	if ok.Code != http.StatusOK {
		t.Fatalf("admin GET /-/telemetry-drops = %d, want 200; body=%s", ok.Code, ok.Body.String())
	}
	var payload map[string]int64
	if err := json.Unmarshal(ok.Body.Bytes(), &payload); err != nil {
		t.Fatalf("decode /-/telemetry-drops response: %v", err)
	}
	if payload["log_flusher_dropped_records"] != 7 || payload["otel_spans_dropped"] != 19 {
		t.Fatalf("unexpected drop counters: %+v", payload)
	}

	reg := metrics.NewRegistry()
	reg.SetCollector("telemetry_drops", srv.TelemetryDropFamilies)
	rendered := reg.Render()
	for _, want := range []string{
		"agentcc_log_flusher_dropped_records_total 7\n",
		"agentcc_otel_spans_dropped_total 19\n",
	} {
		if !strings.Contains(rendered, want) {
			t.Errorf("metrics Render() missing %q:\n%s", want, rendered)
		}
	}
}
