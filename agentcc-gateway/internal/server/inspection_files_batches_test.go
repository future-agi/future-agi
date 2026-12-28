package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestInspectionMetadataFileAndBatchCancelRoutes(t *testing.T) {
	upstream := &dialectUpstream{reply: "ok"}
	up := httptest.NewServer(upstream)
	defer up.Close()

	cfg := &tenant.GuardrailConfig{
		FailOpen: boolPtr(false),
		KeyPolicies: []*tenant.KeyGuardrailPolicy{
			runtimePolicy("custom-pre", "enforce", "block", true, map[string]interface{}{"expression": "false"}),
			runtimePolicy("runtime-post", "enforce", "block", true, nil),
		},
	}
	srv, _ := runtimePolicyServer(t, up.URL, cfg, nil)
	defer srv.asyncWorker.Stop()

	byKey := make(map[string]RouteInspection)
	for _, row := range srv.InspectionInventory() {
		byKey[row.Method+" "+row.Pattern] = row
	}

	notApplicable := []string{
		"GET /v1/files",
		"GET /v1/files/{file_id}",
		"DELETE /v1/files/{file_id}",
		"POST /v1/batches/{batch_id}/cancel",
	}
	for _, key := range notApplicable {
		row, ok := byKey[key]
		if !ok {
			t.Fatalf("route %q missing from InspectionInventory", key)
		}
		if row.Contract.Input != models.InspectionNotApplicable || row.Contract.Output != models.InspectionNotApplicable {
			t.Fatalf("route %q contract = %+v, want not_applicable for input and output", key, row.Contract)
		}
	}

	stillGuarded := []string{
		"GET /v1/files/{file_id}/content",
		"GET /v1/batches/{batch_id}",
	}
	for _, key := range stillGuarded {
		row, ok := byKey[key]
		if !ok {
			t.Fatalf("route %q missing from InspectionInventory", key)
		}
		if row.Contract.Output != models.InspectionUnknown {
			t.Fatalf("route %q output contract = %q, want unknown so content responses remain guarded", key, row.Contract.Output)
		}
	}

	gateway := httptest.NewServer(srv.httpServer.Handler)
	defer gateway.Close()

	for _, tc := range []struct {
		method string
		path   string
	}{
		{http.MethodGet, "/v1/files"},
		{http.MethodGet, "/v1/files/file-missing"},
		{http.MethodDelete, "/v1/files/file-missing"},
		{http.MethodPost, "/v1/batches/batch-missing/cancel"},
	} {
		status, body := inspectionR3HTTP(t, gateway, tc.method, tc.path, "", inspectionR3Headers("a"))
		if status == http.StatusForbidden && (strings.Contains(body, "input_guardrail_unsupported") || strings.Contains(body, "output_guardrail_unsupported")) {
			t.Fatalf("%s %s unexpectedly refused by guardrail contract: status=%d body=%s", tc.method, tc.path, status, body)
		}
	}

	for _, tc := range []struct {
		method string
		path   string
	}{
		{http.MethodGet, "/v1/files/file-missing/content"},
		{http.MethodGet, "/v1/batches/batch-missing"},
	} {
		status, body := inspectionR3HTTP(t, gateway, tc.method, tc.path, "", inspectionR3Headers("a"))
		if status != http.StatusForbidden {
			t.Fatalf("%s %s: status=%d body=%s, want 403 for content-returning route", tc.method, tc.path, status, body)
		}
	}
}
