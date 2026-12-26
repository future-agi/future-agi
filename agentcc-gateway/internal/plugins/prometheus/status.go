package prometheus

import (
	"net/http"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Request counters. Both carry the HTTP status the gateway answered with
// (status_code, one value per HTTP status) and its class (status_class:
// 1xx to 5xx), so a dashboard can alert on a code or a class without
// parsing logs.
const (
	MetricRequestsTotal = "agentcc_requests_total"
	MetricErrorsTotal   = "agentcc_errors_total"
	// MetricRejectedTotal counts requests the gateway refused before its
	// pipeline ran, by reason. They are counted in MetricRequestsTotal and
	// MetricErrorsTotal too.
	MetricRejectedTotal = "agentcc_rejected_requests_total"

	helpRequestsTotal = "Total requests processed"
	helpErrorsTotal   = "Total errors"
	helpRejectedTotal = "Requests refused before the pipeline ran, by reason"
)

// Reasons of MetricRejectedTotal. The set is fixed, so the label stays
// bounded whatever a caller sends.
const (
	// RejectReasonKeyGate is a refusal of the key gate: no key, an unknown,
	// revoked or expired key, an IP ACL denial, a key's allowed_ips or scope.
	RejectReasonKeyGate = "key_gate"
	// RejectReasonAccessGroup is a model the key's access groups do not
	// allow, including a provider-qualified name they do not list.
	RejectReasonAccessGroup = "access_group"
	// RejectReasonRoute is a refusal while the handler chose the request's
	// provider (RequestFlags.RouteRefused): a model the key may not use, a
	// model not found, a provider the key may not use.
	RejectReasonRoute = "route"
)

// responseStatus is the status the gateway answered rc with
// (models.ResponseStatus). A request that holds no answer and recorded no
// failure was answered 200, as the request's span reports it.
func responseStatus(rc *models.RequestContext) int {
	if status := models.ResponseStatus(rc); status > 0 {
		return status
	}
	return http.StatusOK
}

// statusLabels returns the status_code and status_class label values of an
// HTTP status. A value outside 100-599 is not an HTTP status; it is labelled
// "other", so the labels stay bounded.
func statusLabels(status int) (code, class string) {
	if status < 100 || status > 599 {
		return "other", "other"
	}
	return strconv.Itoa(status), strconv.Itoa(status/100) + "xx"
}

// countRejection counts a request refused with status before the pipeline
// ran: once in MetricRejectedTotal under reason, and in the request and
// error counters as a failed request for model and provider (either may be
// empty when the refusal came before the body was read).
func (p *Plugin) countRejection(reason, model, provider string, status int) {
	if p == nil || !p.enabled || p.registry == nil {
		return
	}
	code, class := statusLabels(status)
	p.registry.CounterInc(MetricRejectedTotal, helpRejectedTotal, map[string]string{
		"reason":       reason,
		"status_code":  code,
		"status_class": class,
	})
	p.registry.CounterInc(MetricRequestsTotal, helpRequestsTotal, map[string]string{
		"model":        model,
		"provider":     provider,
		"status":       "error",
		"status_code":  code,
		"status_class": class,
	})
	p.registry.CounterInc(MetricErrorsTotal, helpErrorsTotal, map[string]string{
		"model":        model,
		"provider":     provider,
		"status_code":  code,
		"status_class": class,
	})
}

// ObserveRejection counts a request the handler refused before the
// pipeline ran, with err, for reason (one of the RejectReason values).
func (p *Plugin) ObserveRejection(rc *models.RequestContext, reason string, err *models.APIError) {
	if err == nil {
		return
	}
	model, provider := "", ""
	if rc != nil {
		model, provider = rc.Model, rc.Provider
	}
	p.countRejection(reason, model, provider, err.Status)
}

// ObserveGateRefusal counts a request the key gate refused
// (middleware.GateRefusalObserver). The gate runs before the body is read,
// so the request has no model or provider.
func (p *Plugin) ObserveGateRefusal(_ *http.Request, _ string, err *models.APIError) {
	if err == nil {
		return
	}
	p.countRejection(RejectReasonKeyGate, "", "", err.Status)
}
