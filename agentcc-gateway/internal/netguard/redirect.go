package netguard

import (
	"errors"
	"net/http"
)

// ErrRedirectRefused is the error RefuseRedirect returns. A client using it
// returns it, wrapped in a *url.Error, when the destination answers with a
// redirect.
var ErrRedirectRefused = errors.New("redirect refused")

// RefuseRedirect is an http.Client CheckRedirect that never follows a
// redirect. Clients that send an organization's headers or keys to an address
// the organization chose (guardrail checks, alert channels) use it, so those
// reach only that address. A redirect is an error, never a response, so it is
// not counted as a successful send.
func RefuseRedirect(*http.Request, []*http.Request) error {
	return ErrRedirectRefused
}
