package models

import "strings"

// MarkLimitRefusal marks an error the gateway makes itself when one of its
// limits (a rate limit, a quota, credits, a spend cap) refuses a request, so a
// release boundary can show it (InspectedLimitRefusal). Only the check that
// makes the error calls it, never code that reads a provider's answer. The
// message and the param must hold no text of the request: only the gateway's
// own words, setting names, key IDs, numbers and times.
func (e *APIError) MarkLimitRefusal() *APIError {
	e.limitRefusal = true
	return e
}

// InspectedLimitRefusal is e as a release boundary may show it when e is the
// gateway's own limit refusal, nil for any other error. It is built field by
// field. Metadata and the scope header are left out, since they can carry the
// user or the model the request names.
func (e *APIError) InspectedLimitRefusal() *APIError {
	budget := e.Refusal != nil && e.Refusal.Kind == RefusalKindLimit
	if !budget && !e.limitRefusal || e.Status < 400 || e.Status > 599 ||
		e.UpstreamStatus != 0 || e.ProviderStatus != 0 || e.ProviderRejected {
		return nil
	}
	safe := &APIError{Status: e.Status, Type: e.Type, Code: e.Code, RetryAfterSec: e.RetryAfterSec}
	if budget {
		// A budget block's message can quote the model the request names. Its
		// cause and next step never do, and they carry the reset time.
		refusal := *e.Refusal
		safe.Refusal, safe.Cause, safe.Next = &refusal, e.Cause, e.Next
		safe.Message = e.Cause + " " + e.Next
		return safe
	}
	safe.Message, safe.Param = e.Message, e.Param
	for name, value := range e.Headers {
		if strings.HasPrefix(name, "x-ratelimit-") {
			if safe.Headers == nil {
				safe.Headers = make(map[string]string)
			}
			safe.Headers[name] = value
		}
	}
	return safe
}
