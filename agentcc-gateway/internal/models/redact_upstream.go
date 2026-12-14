package models

import (
	"errors"
	"io"
	"net/url"
	"reflect"
	"regexp"
	"strings"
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
func (e *redactedCause) As(target any) bool   { return asUnredactedTarget(e.target, e.text, target) }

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
func (e *redactedMultiCause) As(target any) bool   { return asUnredactedTarget(e.target, e.text, target) }

// asUnredactedTarget lets errors.As match a concrete error (e.g. *egress.RefusedError)
// when its own text carried no redacted material and it is not a *url.Error.
func asUnredactedTarget(cause error, text string, target any) bool {
	if cause == nil || target == nil || cause.Error() != text {
		return false
	}
	if _, isURLErr := cause.(*url.Error); isURLErr {
		return false
	}
	rv := reflect.ValueOf(target)
	if rv.Kind() != reflect.Ptr || rv.IsNil() {
		return false
	}
	cv := reflect.ValueOf(cause)
	if cv.Type().AssignableTo(rv.Elem().Type()) {
		rv.Elem().Set(cv)
		return true
	}
	return false
}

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

// causeParseErrorValue is what a URL parse error quotes apart from the URL:
// the text after a ':' taken for a port, or an invalid escape. Either can be a
// piece of a password, so neither is shown in a redacted *url.Error chain.
var causeParseErrorValue = regexp.MustCompile(`(invalid port )\\?".*?\\?"( after host)|(invalid URL escape )\\?"(?:\\.|[^"\\]){0,8}?\\?"`)

// redactCauseURLQueries replaces all query parameter values in URLs inside a
// *url.Error chain (e.g. short provider key params like ?k=...) while leaving
// host and path intact.
func isCauseSchemeChar(c byte) bool {
	return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '+' || c == '-' || c == '.'
}

func redactCauseURLQueries(message string) string {
	if !strings.Contains(message, "://") || !strings.Contains(message, "?") {
		return message
	}
	var out strings.Builder
	out.Grow(len(message))
	rest := message
	for {
		i := strings.Index(rest, "://")
		if i < 0 {
			out.WriteString(rest)
			return out.String()
		}
		start := i
		for start > 0 && isCauseSchemeChar(rest[start-1]) {
			start--
		}
		out.WriteString(rest[:start])
		end := i + len("://")
		for end < len(rest) && !isURLTerminator(rest[end]) {
			end++
		}
		raw := rest[start:end]
		qIdx := strings.IndexByte(raw, '?')
		if qIdx >= 0 {
			prefix := raw[:qIdx+1]
			qPart := raw[qIdx+1:]
			frag := ""
			if fIdx := strings.IndexByte(qPart, '#'); fIdx >= 0 {
				frag = qPart[fIdx:]
				qPart = qPart[:fIdx]
			}
			parts := strings.Split(qPart, "&")
			for j, kv := range parts {
				if eq := strings.IndexByte(kv, '='); eq >= 0 {
					parts[j] = kv[:eq+1] + redacted
				}
			}
			out.WriteString(prefix)
			out.WriteString(strings.Join(parts, "&"))
			out.WriteString(frag)
		} else {
			out.WriteString(raw)
		}
		rest = rest[end:]
	}
}

func redactCauseText(message string, misread map[string]bool) string {
	red := RedactCredentials(message)
	if strings.Contains(red, "invalid ") {
		red = causeParseErrorValue.ReplaceAllString(red, "${1}${3}(value not shown)${2}")
	}
	red = redactCauseURLQueries(red)
	return removeMisreadUserinfo(red, misread)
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
