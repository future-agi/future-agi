package chwriter

import (
	"fmt"
	"net/http"
	"regexp"
	"strconv"
	"strings"
)

// StatusError is a non-200 ClickHouse response. Error() keeps the historical
// "CH HTTP <status>: <exception>" text.
type StatusError struct {
	Status int
	// Code is the ClickHouse exception code (0 when the response named none).
	Code int
	// Message is the start of the response body (the DB::Exception line).
	Message string
}

func (e *StatusError) Error() string {
	return fmt.Sprintf("CH HTTP %d: %s", e.Status, e.Message)
}

// ClickHouseStatus returns numeric diagnostics without the response text.
func (e *StatusError) ClickHouseStatus() (status, code int) { return e.Status, e.Code }

var exceptionCode = regexp.MustCompile(`Code: (\d+)\.`)

func newStatusError(resp *http.Response, body []byte) *StatusError {
	e := &StatusError{Status: resp.StatusCode, Message: truncate(string(body), 800)}
	if v := resp.Header.Get("X-ClickHouse-Exception-Code"); v != "" {
		e.Code, _ = strconv.Atoi(strings.TrimSpace(v))
	}
	if e.Code == 0 {
		if m := exceptionCode.FindSubmatch(body); m != nil {
			e.Code, _ = strconv.Atoi(string(m[1]))
		}
	}
	return e
}
