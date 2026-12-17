package otel

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/httppath"
	"github.com/futureagi/agentcc-gateway/internal/models"
	otelpkg "github.com/futureagi/agentcc-gateway/internal/otel"
)

// Span layout (TH-15426):
//
//   - One SERVER span per inbound request: the gateway's own handling, with
//     the HTTP method, the matched route and the status the gateway answered.
//   - One CLIENT child per upstream provider attempt (retries, failovers,
//     fallbacks and hedges each get their own), with the provider, the model
//     and the upstream status.
//
// Both are named "{gen_ai.operation.name} {gen_ai.request.model}", the
// OpenTelemetry GenAI semantic-convention span name ("chat gpt-4o",
// "embeddings text-embedding-3-small"), or the operation alone when the model
// is unknown.

// spanName is the GenAI semantic-convention span name.
func spanName(operation, model string) string {
	if operation == "" {
		operation = "chat"
	}
	if model == "" {
		return operation
	}
	return operation + " " + model
}

// attachHTTPRequest sets the inbound request's method and matched route.
func attachHTTPRequest(ctx context.Context, span *otelpkg.Span) {
	route, ok := models.HTTPRouteFrom(ctx)
	if !ok {
		return
	}
	if route.Method != "" {
		span.SetAttribute("http.request.method", route.Method)
	}
	if route.Route != "" {
		span.SetAttribute("http.route", route.Route)
	}
}

// responseStatus is the HTTP status the gateway answered the request with:
// the failing error's status when the request failed (as the request log
// records it), the status a pass-through handler recorded, else 200.
func responseStatus(rc *models.RequestContext) int {
	if len(rc.Errors) > 0 {
		var apiErr *models.APIError
		if errors.As(rc.Errors[len(rc.Errors)-1], &apiErr) && apiErr.Status > 0 {
			return apiErr.Status
		}
		return http.StatusInternalServerError
	}
	if status, err := strconv.Atoi(rc.Metadata[models.ResponseStatusMetadataKey]); err == nil && status > 0 {
		return status
	}
	return http.StatusOK
}

// cacheType is the cache layer that served a hit ("exact", "semantic",
// "conditional"), or "" when the status does not name one.
func cacheType(cacheStatus string) string {
	if t, ok := strings.CutPrefix(cacheStatus, "hit_"); ok {
		return t
	}
	return ""
}

// attemptSpans builds one CLIENT child span per upstream attempt that was
// sent. Attempts the gateway never sent (skipped, refused by an open circuit)
// made no outbound call, so they get no span. The children carry no tokens
// or cost: those stay on the parent, so a backend that sums them does not
// count a request twice. They carry no error text either, only its class: a
// provider's error message can quote the request back.
func attemptSpans(parent *otelpkg.Span, operation string, attempts []models.Attempt) []*otelpkg.Span {
	if len(attempts) == 0 {
		return nil
	}
	out := make([]*otelpkg.Span, 0, len(attempts))
	for _, a := range attempts {
		if a.Outcome == models.OutcomeSkipped || a.Outcome == models.OutcomeCircuitOpen {
			continue
		}
		child := otelpkg.NewChildSpan(spanName(operation, a.Model), parent.TraceID, parent.SpanID)
		child.Kind = otelpkg.KindClient
		child.ServiceName = parent.ServiceName
		if !a.StartedAt.IsZero() {
			child.StartTime = a.StartedAt
		} else {
			child.StartTime = parent.StartTime
		}
		end := child.StartTime.Add(time.Duration(a.LatencyMs) * time.Millisecond)
		if a.InFlight || a.LatencyMs <= 0 {
			end = parent.EndTime
		}
		if end.Before(child.StartTime) {
			end = child.StartTime
		}
		child.EndTime = end
		child.Duration = end.Sub(child.StartTime)

		// The gateway's trace id joins the child to its request-log row,
		// as it does the parent.
		if id, ok := parent.Attributes["agentcc.trace_id"]; ok {
			child.SetAttribute("agentcc.trace_id", id)
		}
		if id, ok := parent.Attributes["agentcc.request_id"]; ok {
			child.SetAttribute("agentcc.request_id", id)
		}
		child.SetAttribute("gen_ai.operation.name", operation)
		if a.Provider != "" {
			child.SetAttribute("gen_ai.provider.name", a.Provider)
			child.SetAttribute("gen_ai.system", a.Provider)
		}
		if a.Model != "" {
			child.SetAttribute("gen_ai.request.model", a.Model)
		}
		if a.ServedModel != "" {
			child.SetAttribute("gen_ai.response.model", a.ServedModel)
		}
		if a.StatusCode > 0 {
			child.SetAttribute("http.response.status_code", a.StatusCode)
		}
		child.SetAttribute("agentcc.attempt.index", a.Index)
		if a.Kind != "" {
			child.SetAttribute("agentcc.attempt.kind", string(a.Kind))
		}
		if a.Reason != "" {
			child.SetAttribute("agentcc.attempt.reason", a.Reason)
		}
		if a.Outcome != "" {
			child.SetAttribute("agentcc.attempt.outcome", string(a.Outcome))
		}
		if a.Outcome == models.OutcomeError || a.Outcome == models.OutcomeTimeout {
			child.Status = otelpkg.StatusError.String()
			errType := string(a.ErrorClass)
			if errType == "" && a.StatusCode > 0 {
				errType = strconv.Itoa(a.StatusCode)
			}
			if errType == "" {
				errType = string(a.Outcome)
			}
			child.SetAttribute("error.type", errType)
		}
		out = append(out, child)
	}
	return out
}

// ObserveGateRefusal exports a SERVER span for a request the key gate
// refused before routing (middleware.GateRefusalObserver): an IP ACL denial,
// a missing or unknown key, a key's allowed_ips or scope, an org mismatch.
// No route was matched and no call type is known yet, so the span is named
// by the method alone, as the HTTP semantic conventions name a server span
// with no route. The caller is not authenticated, so it carries nothing the
// caller sent beyond the method and path; the error is its code, never its
// message.
func (p *Plugin) ObserveGateRefusal(r *http.Request, traceID string, apiErr *models.APIError) {
	if p == nil || !p.enabled || r == nil || apiErr == nil {
		return
	}
	requestID := models.GetRequestID(r.Context())
	if !p.shouldSample(requestID) {
		return
	}
	span := otelpkg.NewSpan(r.Method, p.serviceName)
	span.Kind = otelpkg.KindServer
	if traceID != "" {
		span.TraceID = traceID
	}
	if p.tracePropagation {
		if tid, parentID, ok := parseTraceparent(r.Header.Get("traceparent")); ok {
			if traceID != "" {
				span.SetAttribute("agentcc.trace_id", traceID)
			}
			span.TraceID = tid
			span.ParentID = parentID
		}
	}
	if requestID != "" {
		span.SetAttribute("agentcc.request_id", requestID)
	}
	span.SetAttribute("http.request.method", r.Method)
	span.SetAttribute("url.path", httppath.Canonical(r.URL.Path))
	status := apiErr.Status
	if status <= 0 {
		status = http.StatusInternalServerError
	}
	span.SetAttribute("http.response.status_code", status)
	span.SetAttribute("error.type", strconv.Itoa(status))
	code := apiErr.Code
	if code == "" {
		code = http.StatusText(status)
	}
	span.SetError(code)
	for k, v := range p.attributes {
		span.SetAttribute("resource."+k, v)
	}
	span.End()
	if err := p.exporter.Export([]*otelpkg.Span{span}); err != nil {
		slog.Warn("otel export error", "error", err, "request_id", requestID)
	}
}
