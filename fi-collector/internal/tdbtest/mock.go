// Package tdbtest stands in for TrajectDB in tests: Ack makes a handler answer
// inserts as TrajectDB does, and Start runs the real server.
package tdbtest

import (
	"bytes"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
)

// NewServer is httptest.NewServer with h behind Ack.
func NewServer(h http.Handler) *httptest.Server { return httptest.NewServer(Ack(h)) }

// Ack confirms every insert h accepts: when h answers an INSERT with 200, or
// not at all, and writes no body, the answer is TrajectDB's "OK <rows>". Any
// other answer of h is passed through. h need not read the request body.
func Ack(h http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body := &lineCounter{ReadCloser: r.Body}
		r.Body = body
		answer := &answerWriter{ResponseWriter: w}
		h.ServeHTTP(answer, r)
		if answer.wrote || (answer.status != 0 && answer.status != http.StatusOK) || !IsInsert(r) {
			return
		}
		_, _ = io.Copy(io.Discard, body)
		fmt.Fprintf(w, "OK %d\n", body.lines)
	})
}

// IsInsert reports whether r is an INSERT ... FORMAT JSONEachRow request.
func IsInsert(r *http.Request) bool {
	return strings.HasPrefix(r.URL.Query().Get("query"), "INSERT INTO ")
}

// Table is the table an insert request names, "" for any other request.
func Table(r *http.Request) string {
	rest, ok := strings.CutPrefix(r.URL.Query().Get("query"), "INSERT INTO ")
	if !ok {
		return ""
	}
	table, _, _ := strings.Cut(rest, " ")
	return table
}

// lineCounter counts the rows (lines) of a JSONEachRow body as it is read.
type lineCounter struct {
	io.ReadCloser
	lines int
}

func (c *lineCounter) Read(p []byte) (int, error) {
	n, err := c.ReadCloser.Read(p)
	c.lines += bytes.Count(p[:n], []byte{'\n'})
	return n, err
}

// answerWriter records what a handler answered.
type answerWriter struct {
	http.ResponseWriter
	status int
	wrote  bool
}

func (a *answerWriter) WriteHeader(status int) {
	if a.status == 0 {
		a.status = status
	}
	a.ResponseWriter.WriteHeader(status)
}

func (a *answerWriter) Write(p []byte) (int, error) {
	a.wrote = a.wrote || len(p) > 0
	return a.ResponseWriter.Write(p)
}

func (a *answerWriter) Flush() { _ = http.NewResponseController(a.ResponseWriter).Flush() }

// Unwrap lets http.ResponseController reach the server's own writer.
func (a *answerWriter) Unwrap() http.ResponseWriter { return a.ResponseWriter }
