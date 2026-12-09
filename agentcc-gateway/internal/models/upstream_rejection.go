package models

import "net/http"

// NativeRelayStatusError accepts only 2xx responses. Provider error statuses
// keep their HTTP meaning; any other non-success status becomes a 502.
func NativeRelayStatusError(status int) *APIError {
	if status >= http.StatusOK && status < http.StatusMultipleChoices {
		return nil
	}
	errType, message := upstreamRejectionText(status)
	err := ErrUpstreamProvider(status, message)
	err.UpstreamStatus = status
	if status >= 400 && status < 600 {
		err.Status = status
		err.Type = errType
	}
	return err
}

// UpstreamRejectionMessage describes a provider refusal from its status alone.
func UpstreamRejectionMessage(status int) string {
	_, message := upstreamRejectionText(status)
	return message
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
