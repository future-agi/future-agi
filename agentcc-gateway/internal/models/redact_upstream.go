package models

import (
	"errors"
	"io"
	"net/url"
)

// minReadMargin is the least ReadForCaller reads past what it keeps.
const minReadMargin = 4096

// readMargin is how far ReadForCaller reads past what it keeps: at least the
// longest registered credential, in any of its spellings.
func readMargin() int {
	margin := minReadMargin
	for _, secret := range registeredSecrets() {
		margin = max(margin, len(secret.raw), len(secret.escaped))
		for _, form := range secret.others {
			margin = max(margin, len(form))
		}
	}
	return margin
}

// ReadForCaller reads the start of an upstream's error body, at most keep
// bytes of it, for a message to the caller, with RedactForCaller applied. It
// reads further than it keeps and redacts before it cuts, so a credential
// that crosses the cut is removed whole instead of leaving its start in the
// message. When the body is longer than what it reads, the last margin bytes
// read may hold the start of a credential cut off by the read, so those are
// never kept, however much redaction has shortened the text before them.
func ReadForCaller(r io.Reader, keep int) string {
	margin := readMargin()
	body, _ := io.ReadAll(io.LimitReader(r, int64(keep+margin)))
	text := RedactForCaller(string(body))
	limit := keep
	if len(body) == keep+margin {
		limit = min(keep, max(len(text)-margin, 0))
	}
	if len(text) > limit {
		text = text[:limit]
	}
	return text
}

// redactedError is an error whose text has had URL credentials removed.
type redactedError struct {
	text  string
	cause error
}

func (e *redactedError) Error() string { return e.text }
func (e *redactedError) Unwrap() error { return e.cause }

// RedactURLError returns err with RedactCredentials applied to its text, for
// an error from building or sending an HTTP request, which quotes the request
// URL. It unwraps to the cause inside a *url.Error rather than to err itself,
// so errors.Is still finds a deadline or a cancellation, while nothing reached
// through it carries the URL.
func RedactURLError(err error) error {
	if err == nil {
		return nil
	}
	var cause error
	var urlErr *url.Error
	if errors.As(err, &urlErr) {
		cause = urlErr.Err
	}
	return &redactedError{text: RedactCredentials(err.Error()), cause: cause}
}

// requestURLNotParsed is what RedactRequestError says of a request URL that
// does not parse.
const requestURLNotParsed = "the request URL does not parse (value not shown)"

// RedactRequestError is RedactSecrets for an error from building or sending an
// HTTP request, for the gateway's own logs. When the request URL does not
// parse, none of the error is shown: the parse error quotes the URL, and can
// quote a piece of its userinfo on its own.
func RedactRequestError(err error) string {
	var urlErr *url.Error
	if errors.As(err, &urlErr) && urlErr.Op == "parse" {
		return requestURLNotParsed
	}
	return RedactSecrets(err.Error())
}
