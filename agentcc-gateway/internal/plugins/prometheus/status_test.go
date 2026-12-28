package prometheus

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func wantLine(t *testing.T, out, line string) {
	t.Helper()
	if !strings.Contains(out, line+"\n") {
		t.Fatalf("missing %s in:\n%s", line, out)
	}
}

func dontWant(t *testing.T, out, prefix string) {
	t.Helper()
	if strings.Contains(out, prefix) {
		t.Fatalf("unexpected %s in:\n%s", prefix, out)
	}
}

// Each request counts under the status the gateway answered with and its
// class, in both counters, for a success, a client error and a server error.
func TestStatusLabelsOnRequestAndErrorCounters(t *testing.T) {
	cases := []struct {
		name       string
		build      func(rc *models.RequestContext)
		status     string
		code       string
		class      string
		wantErrors bool
	}{
		{"ok_200", func(rc *models.RequestContext) {}, "ok", "200", "2xx", false},
		{"forbidden_403", func(rc *models.RequestContext) {
			rc.Response = nil
			rc.AddError(models.ErrForbidden(`model "gpt-4" is not available for this API key`))
		}, "error", "403", "4xx", true},
		{"rate_limited_429", func(rc *models.RequestContext) {
			rc.Response = nil
			rc.AddError(models.ErrTooManyRequests("rate limit exceeded"))
		}, "error", "429", "4xx", true},
		{"bad_gateway_502", func(rc *models.RequestContext) {
			rc.Response = nil
			rc.AddError(models.ErrUpstreamProvider(0, "dial tcp: connection refused"))
		}, "error", "502", "5xx", true},
		{"gateway_timeout_504", func(rc *models.RequestContext) {
			rc.Response = nil
			rc.AddError(models.ErrGatewayTimeout("provider did not answer in time"))
		}, "error", "504", "5xx", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			reg := metrics.NewRegistry()
			p := New(reg, true)
			rc := newTestRC()
			tc.build(rc)
			p.ProcessResponse(context.Background(), rc)

			out := reg.Render()
			wantLine(t, out, `agentcc_requests_total{model="gpt-4-0613",provider="openai",status="`+tc.status+
				`",status_class="`+tc.class+`",status_code="`+tc.code+`"} 1`)
			if tc.wantErrors {
				wantLine(t, out, `agentcc_errors_total{model="gpt-4-0613",provider="openai",status_class="`+
					tc.class+`",status_code="`+tc.code+`"} 1`)
			} else {
				dontWant(t, out, "agentcc_errors_total{")
			}
			dontWant(t, out, "agentcc_rejected_requests_total{")
		})
	}
}

// A timeout before the provider call records no error (engine.Process sets
// the flag and returns), yet it failed: it counts as an error, answered 408.
func TestPreProviderTimeoutCountsAsError(t *testing.T) {
	reg := metrics.NewRegistry()
	p := New(reg, true)
	rc := newTestRC()
	rc.Response = nil
	rc.Flags.Timeout = true
	p.ProcessResponse(context.Background(), rc)

	out := reg.Render()
	wantLine(t, out, `agentcc_requests_total{model="gpt-4-0613",provider="openai",status="error",status_class="4xx",status_code="408"} 1`)
	wantLine(t, out, `agentcc_errors_total{model="gpt-4-0613",provider="openai",status_class="4xx",status_code="408"} 1`)
}

// A short-circuit that answered (a cache hit) is a success; one that refused
// records its error and counts as one.
func TestShortCircuitCountsByOutcome(t *testing.T) {
	reg := metrics.NewRegistry()
	p := New(reg, true)

	hit := newTestRC()
	hit.Flags.ShortCircuited = true
	hit.Flags.CacheHit = true
	p.ProcessResponse(context.Background(), hit)

	refused := newTestRC()
	refused.Response = nil
	refused.Flags.ShortCircuited = true
	refused.AddError(models.ErrGuardrailBlocked("content_blocked", "blocked"))
	p.ProcessResponse(context.Background(), refused)

	out := reg.Render()
	wantLine(t, out, `agentcc_requests_total{model="gpt-4-0613",provider="openai",status="ok",status_class="2xx",status_code="200"} 1`)
	wantLine(t, out, `agentcc_requests_total{model="gpt-4-0613",provider="openai",status="error",status_class="4xx",status_code="403"} 1`)
	wantLine(t, out, `agentcc_errors_total{model="gpt-4-0613",provider="openai",status_class="4xx",status_code="403"} 1`)
}

// A refusal answered while the handler chose the provider
// (RequestFlags.RouteRefused) is a request, an error and a rejection.
func TestRouteRefusalCountsAsRejected(t *testing.T) {
	reg := metrics.NewRegistry()
	p := New(reg, true)
	rc := newTestRC()
	rc.Response = nil
	rc.Flags.RouteRefused = true
	rc.AddError(models.ErrForbidden(`model "gpt-4" is not available for this API key`))
	p.ProcessResponse(context.Background(), rc)

	out := reg.Render()
	wantLine(t, out, `agentcc_rejected_requests_total{reason="route",status_class="4xx",status_code="403"} 1`)
	wantLine(t, out, `agentcc_requests_total{model="gpt-4-0613",provider="openai",status="error",status_class="4xx",status_code="403"} 1`)
}

// A refusal the handler writes before the pipeline, and one of the key gate,
// each count once as a rejection by reason and once in the request and
// error counters.
func TestRejectionsBeforeThePipelineAreCounted(t *testing.T) {
	reg := metrics.NewRegistry()
	p := New(reg, true)

	rc := &models.RequestContext{Model: "gpt-4o", Metadata: map[string]string{}}
	p.ObserveRejection(rc, RejectReasonAccessGroup, models.ErrForbidden("not in access group"))
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	p.ObserveGateRefusal(r, "trace", models.ErrUnauthorized("missing API key"))
	p.ObserveGateRefusal(r, "trace", nil)
	p.ObserveRejection(rc, RejectReasonAccessGroup, nil)

	out := reg.Render()
	wantLine(t, out, `agentcc_rejected_requests_total{reason="access_group",status_class="4xx",status_code="403"} 1`)
	wantLine(t, out, `agentcc_rejected_requests_total{reason="key_gate",status_class="4xx",status_code="401"} 1`)
	wantLine(t, out, `agentcc_requests_total{model="gpt-4o",provider="",status="error",status_class="4xx",status_code="403"} 1`)
	wantLine(t, out, `agentcc_errors_total{model="gpt-4o",provider="",status_class="4xx",status_code="403"} 1`)
	wantLine(t, out, `agentcc_requests_total{model="",provider="",status="error",status_class="4xx",status_code="401"} 1`)
	wantLine(t, out, `agentcc_errors_total{model="",provider="",status_class="4xx",status_code="401"} 1`)
}

// A disabled plugin counts no rejection either.
func TestRejectionsNotCountedWhenDisabled(t *testing.T) {
	reg := metrics.NewRegistry()
	p := New(reg, false)
	p.ObserveGateRefusal(httptest.NewRequest(http.MethodGet, "/v1/models", nil), "", models.ErrUnauthorized("no key"))
	out := reg.Render()
	for _, name := range []string{MetricRejectedTotal, MetricRequestsTotal, MetricErrorsTotal} {
		dontWant(t, out, name)
	}
}

// The status labels are bounded: one value per HTTP status, "other" for a
// value that is not one.
func TestStatusLabelsBounded(t *testing.T) {
	cases := map[int][2]string{
		200: {"200", "2xx"}, 304: {"304", "3xx"}, 499: {"499", "4xx"}, 599: {"599", "5xx"},
		0: {"other", "other"}, 99: {"other", "other"}, 600: {"other", "other"}, -1: {"other", "other"},
	}
	for status, want := range cases {
		code, class := statusLabels(status)
		if code != want[0] || class != want[1] {
			t.Fatalf("statusLabels(%d) = %q, %q; want %q, %q", status, code, class, want[0], want[1])
		}
	}
}
