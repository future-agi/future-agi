package models

import (
	"fmt"
	"net/http"
)

// UpstreamRejection maps a provider rejection to gateway-owned error fields.
func UpstreamRejection(upstreamStatus int) *APIError {
	status := upstreamStatus
	if status < 400 || status > 599 {
		status = http.StatusBadGateway
	}
	errType, message := upstreamRejectionText(status)
	return &APIError{
		Status:            status,
		Type:              errType,
		Code:              fmt.Sprintf("provider_%d", status),
		Message:           message,
		UpstreamStatus:    upstreamStatus,
		upstreamRejection: true,
	}
}

// InspectedUpstreamRejection reconstructs a gateway-mapped rejection from
// numeric statuses only. A failed Responses body may have arrived over HTTP 200.
func (e *APIError) InspectedUpstreamRejection() *APIError {
	if !e.upstreamRejection || e.Status < 400 || e.Status > 599 {
		return nil
	}
	if e.UpstreamStatus == 0 && e.Status == http.StatusBadGateway {
		return UpstreamRejection(0) // The connection ended before a status arrived.
	}
	if e.UpstreamStatus < 100 || e.UpstreamStatus > 599 {
		return nil
	}
	safe := UpstreamRejection(e.Status)
	safe.UpstreamStatus = e.UpstreamStatus
	return safe
}

func upstreamRejectionText(status int) (errType, message string) {
	switch {
	case status == http.StatusUnauthorized:
		return ErrTypeAuthentication, "The provider did not accept the credentials configured for it."
	case status == http.StatusForbidden:
		return ErrTypePermission, "The provider refused permission for this request."
	case status == http.StatusNotFound:
		return ErrTypeNotFound, "The provider could not find the requested resource."
	case status == http.StatusRequestTimeout:
		return ErrTypeTimeout, "The provider timed out waiting for the request."
	case status == http.StatusTooManyRequests:
		return ErrTypeRateLimit, "The provider is rate limiting requests. Retry after a short wait."
	case status >= 400 && status < 500:
		return ErrTypeInvalidRequest, "The provider rejected the request as invalid."
	default:
		return ErrTypeUpstream, "The provider could not complete the request."
	}
}
