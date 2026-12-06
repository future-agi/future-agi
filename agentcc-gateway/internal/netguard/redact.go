package netguard

import (
	"errors"
	"net/url"
)

// RedactURLError returns err, a request's error, with the URL a *url.Error in
// it names cut down to scheme, host and path: user info, the query and the
// fragment can carry a credential, and the error reaches the gateway's logs.
// The clients that call an address an operator or organization configured
// (guardrail checks) pass their request and transport errors through it. Any
// other error is returned as it is.
func RedactURLError(err error) error {
	var urlErr *url.Error
	if !errors.As(err, &urlErr) {
		return err
	}
	return &url.Error{Op: urlErr.Op, URL: RedactURL(urlErr.URL), Err: urlErr.Err}
}

// RedactURL is raw without user info, query or fragment, or a fixed
// placeholder when raw does not parse.
func RedactURL(raw string) string {
	u, err := url.Parse(raw)
	if err != nil {
		return "[configured endpoint]"
	}
	u.User = nil
	u.RawQuery = ""
	u.ForceQuery = false
	u.Fragment = ""
	u.RawFragment = ""
	return u.String()
}
