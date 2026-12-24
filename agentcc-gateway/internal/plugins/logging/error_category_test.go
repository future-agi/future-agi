package logging

import (
	"encoding/json"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func assertLogErrorCategory(t *testing.T, surface string, value any, want string) {
	t.Helper()
	raw, err := json.Marshal(value)
	if err != nil {
		t.Fatalf("%s: encode JSON: %v", surface, err)
	}
	var fields map[string]any
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatalf("%s: decode JSON: %v", surface, err)
	}
	got, present := fields["error_category"]
	if want == "" {
		if present {
			t.Errorf("%s: error_category = %v, want omitted", surface, got)
		}
	} else if got != want {
		t.Errorf("%s: error_category = %v, want %q", surface, got, want)
	}
}

func TestErrorCategoryInRequestLogFormats(t *testing.T) {
	gatewayRefusal := func(code string) *models.APIError {
		return &models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: code, Message: "gateway refused the request"}
	}
	upstreamRefusal := func(code string) *models.APIError {
		return &models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: code,
			Message: "upstream refused the request", UpstreamStatus: http.StatusTooManyRequests}
	}
	cases := []struct {
		name string
		err  *models.APIError
		want string
	}{
		{"budget_exceeded", gatewayRefusal("budget_exceeded"), "budget"},
		{"org_budget_exceeded", gatewayRefusal("org_budget_exceeded"), "budget"},
		{"budget_throttled", gatewayRefusal("budget_throttled"), "budget"},
		{"usage_paused", gatewayRefusal("usage_paused"), "budget"},
		{"managed_spend_velocity", gatewayRefusal("managed_spend_velocity"), "budget"},
		{"rate_limit_exceeded", gatewayRefusal("rate_limit_exceeded"), "rate_limit"},
		{"account_pool_exhausted", gatewayRefusal("account_pool_exhausted"), "rate_limit"},
		{"token_rate_limit_exceeded", gatewayRefusal("token_rate_limit_exceeded"), "rate_limit"},
		{"upstream_budget_code", upstreamRefusal("budget_exceeded"), "provider"},
		{"upstream_rate_limit_code", upstreamRefusal("rate_limit_exceeded"), "provider"},
		{"upstream_provider_constructor", models.ErrUpstreamProvider(http.StatusTooManyRequests, "upstream refused the request"), "provider"},
		// A provider answer can have ErrorSource=provider without UpstreamStatus.
		{"provider_source_without_upstream_status", &models.APIError{Status: http.StatusBadRequest, Type: models.ErrTypeInvalidRequest,
			Code: "budget_exceeded", Message: "provider rejected the request", ProviderStatus: http.StatusBadRequest}, "provider"},
		{"success", nil, ""},
		{"invalid_request", &models.APIError{Status: http.StatusBadRequest, Type: models.ErrTypeInvalidRequest, Code: "invalid_request"}, ""},
		{"unrelated_429", gatewayRefusal("quota_exceeded"), ""},
		// OME-1804: model/policy refusals must NOT be categorized as provider outages.
		{"model_banned_403", &models.APIError{Status: http.StatusForbidden, ProviderStatus: http.StatusForbidden, Type: models.ErrTypeUpstream, Code: "provider_403", Message: "Model openai/banned is banned for this region"}, ""},
		{"provider_model_not_permitted", &models.APIError{Status: http.StatusForbidden, ProviderStatus: http.StatusForbidden, Type: models.ErrTypeUpstream, Code: "provider_model_not_permitted", Message: "model not permitted"}, ""},
		{"content_policy_400", &models.APIError{Status: http.StatusBadRequest, ProviderStatus: http.StatusBadRequest, Type: models.ErrTypeInvalidRequest, Code: "content_policy_violation", Message: "blocked by safety filter"}, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rc := errorSourceRequest(t, nil, nil)
			wantStatus := http.StatusOK
			if tc.err == nil {
				rc.Response = &models.ChatCompletionResponse{}
			} else {
				rc.AddError(tc.err)
				wantStatus = tc.err.Status
			}
			rec := buildRecord(rc, config.RequestLoggingConfig{Enabled: true})
			if rec.StatusCode != wantStatus {
				t.Fatalf("buildRecord status_code = %d, want %d", rec.StatusCode, wantStatus)
			}
			assertLogErrorCategory(t, "buildRecord", rec, tc.want)
			assertLogErrorCategory(t, "buildLogEntryV1", buildLogEntryV1(rec), tc.want)

			// The category is retained even when the log keeps no error text.
			opts := LogEntryOptions{ContentMode: models.ContentModeNone}
			v2 := rc.SnapshotV2()
			assertLogErrorCategory(t, "buildLogEntry (v2)", buildLogEntry(rec, &v2, nil, opts), tc.want)

			// Exercise the payload used by the spool without a Redis dependency.
			var flusher LogFlusher
			flusher.states = map[string]*requestState{rec.RequestID: {v2: v2, opts: opts}}
			entries, err := flusher.spoolEntries([]TraceRecord{rec})
			if err != nil || len(entries) != 1 {
				t.Fatalf("spoolEntries returned %d entries, err = %v; want one entry", len(entries), err)
			}
			assertLogErrorCategory(t, "spooled entry", entries[0], tc.want)
		})
	}
}

func TestErrorCategoryInLogEntrySchema(t *testing.T) {
	const schema = "log-entry-v2.schema.json"
	for _, tc := range []struct {
		name     string
		category string
		valid    bool
	}{
		{"omitted", "", true},
		{"budget", "budget", true},
		{"rate_limit", "rate_limit", true},
		{"provider", "provider", true},
		{"denied", "denied", false},
		{"unknown", "future_category", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			entry := schematest.ReadExample(t, "log-entry-v2.json")
			delete(entry, "error_category")
			if tc.category != "" {
				entry["error_category"] = tc.category
			}
			errs := schematest.Validate(t, schema, entry)
			if tc.valid && len(errs) != 0 {
				t.Errorf("%s rejected %s error_category: %v", schema, tc.name, errs)
			}
			if !tc.valid && len(errs) == 0 {
				t.Errorf("%s accepted error_category %q; want a validation error", schema, tc.category)
			}
		})
	}
}
