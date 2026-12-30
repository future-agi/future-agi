package tdbwriter

import (
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// errorClassHeader names why TrajectDB refused a request. It is not on every
// refusal (a malformed row, for one, has none), so the status decides where the
// class is absent.
const errorClassHeader = "X-TrajectDB-Error-Class"

// ErrInterrupted means the answer to an insert stopped half-way: the rows may
// have been stored.
var ErrInterrupted = errors.New("interrupted insert response")

// StatusError is a TrajectDB response that did not confirm a request.
type StatusError struct {
	Status int
	// Class is X-TrajectDB-Error-Class, "" when the response had none.
	Class string
	// Code is the number in the response text's "Code: N.", 0 without one.
	Code int
	// RetryAfter is how long the server asked to wait, 0 when it did not.
	RetryAfter time.Duration
	// Message is the start of the response body. It can quote row values:
	// never log it.
	Message string
}

func (e *StatusError) Error() string {
	if e.Class != "" {
		return fmt.Sprintf("TrajectDB HTTP %d (%s): %s", e.Status, e.Class, e.Message)
	}
	return fmt.Sprintf("TrajectDB HTTP %d: %s", e.Status, e.Message)
}

var errorCode = regexp.MustCompile(`^\s*Code: (\d+)\.`)

func newStatusError(resp *http.Response, body []byte, now time.Time) *StatusError {
	e := &StatusError{
		Status:     resp.StatusCode,
		Class:      strings.ToLower(strings.TrimSpace(resp.Header.Get(errorClassHeader))),
		RetryAfter: retryAfter(resp.Header.Get("Retry-After"), now),
		Message:    truncate(string(body), 800),
	}
	if m := errorCode.FindSubmatch(body); m != nil {
		e.Code, _ = strconv.Atoi(string(m[1]))
	}
	return e
}

// retryAfter reads a Retry-After header: seconds, or an HTTP date.
func retryAfter(v string, now time.Time) time.Duration {
	v = strings.TrimSpace(v)
	if v == "" {
		return 0
	}
	if secs, err := strconv.Atoi(v); err == nil {
		return time.Duration(max(secs, 0)) * time.Second
	}
	if at, err := http.ParseTime(v); err == nil {
		return max(at.Sub(now), 0)
	}
	return 0
}

// Retryable reports whether the same request may succeed later. The class wins
// over the status: TrajectDB answers a fixed capacity limit with a 5xx too.
func (e *StatusError) Retryable() bool {
	switch e.Class {
	case "deterministic_client", "not_found", "permission_denied", "payload_too_large", "limit_reached":
		return false
	case "io", "storage", "storage_full", "corruption", "lock_poisoned", "node_local",
		"upstream_http", "timeout", "cancelled", "resource_exhausted":
		return true
	}
	switch e.Status {
	case http.StatusConflict:
		// The same Idempotency-Key is still being applied; without a wait it
		// is a conflict no retry resolves.
		return e.RetryAfter > 0
	case http.StatusRequestTimeout, http.StatusTooManyRequests:
		return true
	}
	return e.Status >= 500
}

// refusesRows reports whether the refusal is about the rows sent, so that the
// same rows in smaller inserts can have another outcome: TrajectDB refuses a
// whole insert for one bad row.
func (e *StatusError) refusesRows() bool {
	if e.Class == "not_found" || e.Class == "permission_denied" {
		return false
	}
	switch e.Status {
	case http.StatusBadRequest, http.StatusRequestEntityTooLarge, http.StatusUnprocessableEntity:
		return true
	}
	return false
}

// TableMissing reports whether err says the table does not exist.
func TableMissing(err error) bool {
	var se *StatusError
	return errors.As(err, &se) && (se.Class == "not_found" || se.Status == http.StatusNotFound)
}

func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n] + "…(truncated)"
}
