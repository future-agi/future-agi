package models

import (
	"errors"
	"io"
	"net"
	"net/url"
)

// minReadMargin is the least ReadForCaller reads past what it keeps.
const minReadMargin = 4096

// readMargin is how far ReadForCaller reads past what it keeps: at least the
// longest registered credential, in either of its forms.
func readMargin() int {
	margin := minReadMargin
	for _, secret := range registeredSecrets() {
		margin = max(margin, len(secret.raw), len(secret.escaped))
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

// maxRedactedCauseDepth bounds recursive error-chain redaction against cyclic
// Unwrap implementations.
const maxRedactedCauseDepth = 32

// redactedError is an error whose text has had URL credentials removed.
type redactedError struct {
	text  string
	cause error
}

func (e *redactedError) Error() string { return e.text }
func (e *redactedError) Unwrap() error { return e.cause }

// redactedCause wraps an error in a redacted *url.Error cause chain so every
// reachable error's text is redacted while errors.Is still matches the
// original error and anything it wraps.
type redactedCause struct {
	text   string
	target error
	next   error
}

func (e *redactedCause) Error() string        { return e.text }
func (e *redactedCause) Unwrap() error        { return e.next }
func (e *redactedCause) Is(target error) bool { return errors.Is(e.target, target) }
func (e *redactedCause) As(target any) bool {
	switch target.(type) {
	case **url.Error, **net.OpError, **net.DNSError, **net.AddrError:
		return false
	}
	return errors.As(e.target, target)
}

// redactedMultiCause mirrors a multi-unwrap cause (Unwrap() []error) with each
// child redacted so walking either Unwrap form never yields unredacted text.
type redactedMultiCause struct {
	text     string
	target   error
	children []error
}

func (e *redactedMultiCause) Error() string        { return e.text }
func (e *redactedMultiCause) Unwrap() []error      { return e.children }
func (e *redactedMultiCause) Is(target error) bool { return errors.Is(e.target, target) }

// netErrorLike matches net.Error structurally without referencing the
// deprecated net.Error.Temporary method directly.
type netErrorLike interface {
	error
	Timeout() bool
	Temporary() bool
}

// redactedNetCause preserves net.Error (Timeout) checks on a redacted cause
// without exposing the underlying concrete network error struct or its text.
type redactedNetCause struct {
	*redactedCause
	timeout   bool
	temporary bool
}

func (e *redactedNetCause) Timeout() bool   { return e.timeout }
func (e *redactedNetCause) Temporary() bool { return e.temporary }

func addMisreadFromURL(rawURL string, misread map[string]bool) map[string]bool {
	if rawURL == "" {
		return misread
	}
	var pieces []string
	redactURL(rawURL, 0, &pieces)
	if len(pieces) == 0 {
		return misread
	}
	out := make(map[string]bool, len(misread)+len(pieces))
	for k, v := range misread {
		out[k] = v
	}
	for _, piece := range pieces {
		out[piece] = true
	}
	return out
}

func redactCauseText(message string, misread map[string]bool) string {
	redacted := RedactCredentials(message)
	if len(misread) > 0 {
		secrets := make([]string, 0, len(misread))
		for s := range misread {
			secrets = append(secrets, s)
		}
		redacted = redactPortEcho(redacted, secrets)
	}
	return removeMisreadUserinfo(redacted, misread)
}

func redactCause(cause error, misread map[string]bool, depth int) error {
	if cause == nil {
		return nil
	}
	if urlErr, ok := cause.(*url.Error); ok {
		misread = addMisreadFromURL(urlErr.URL, misread)
	}
	text := redactCauseText(cause.Error(), misread)
	if depth < maxRedactedCauseDepth {
		if multi, ok := cause.(interface{ Unwrap() []error }); ok {
			raw := multi.Unwrap()
			children := make([]error, 0, len(raw))
			for _, child := range raw {
				if child != nil {
					children = append(children, redactCause(child, misread, depth+1))
				}
			}
			return &redactedMultiCause{text: text, target: cause, children: children}
		}
	}
	var next error
	if depth < maxRedactedCauseDepth {
		if inner := errors.Unwrap(cause); inner != nil {
			next = redactCause(inner, misread, depth+1)
		}
	}
	node := &redactedCause{text: text, target: cause, next: next}
	if ne, ok := cause.(netErrorLike); ok {
		return &redactedNetCause{
			redactedCause: node,
			timeout:       ne.Timeout(),
			temporary:     ne.Temporary(),
		}
	}
	return node
}

// RedactURLError returns err with RedactCredentials applied to its text, for
// an error from building or sending an HTTP request, which quotes the request
// URL. It unwraps to a redacted wrapper of the cause inside a *url.Error
// rather than to err or the raw cause itself, so errors.Is still finds a
// deadline or a cancellation and net.Error timeout checks still hold, while
// nothing reached through Unwrap carries URL credentials or misread userinfo.
func RedactURLError(err error) error {
	if err == nil {
		return nil
	}
	var misread map[string]bool
	var cause error
	var urlErr *url.Error
	if errors.As(err, &urlErr) && urlErr != nil {
		misread = addMisreadFromURL(urlErr.URL, nil)
		cause = redactCause(urlErr.Err, misread, 0)
	}
	return &redactedError{
		text:  redactCauseText(err.Error(), misread),
		cause: cause,
	}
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
