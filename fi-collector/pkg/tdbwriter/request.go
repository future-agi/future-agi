package tdbwriter

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// insertURL is the endpoint that inserts JSONEachRow lines into table.
func (w *Writer) insertURL(table string) string {
	return w.endpoint(url.Values{"query": {"INSERT INTO " + table + " FORMAT JSONEachRow"}})
}

func (w *Writer) endpoint(q url.Values) string {
	q.Set("database", w.cfg.Database)
	return strings.TrimRight(w.cfg.URL, "/") + "/?" + q.Encode()
}

// idempotencyKey is the same for every attempt at one insert, and different for
// any other: it is a digest of the target and of the exact bytes sent. A retry
// of an insert whose answer was lost is then answered from TrajectDB's receipt
// instead of being applied twice. Receipts live in the server's memory, so
// across a restart the rows' own version columns make the retry harmless.
func idempotencyKey(target string, body []byte) string {
	h := sha256.New()
	io.WriteString(h, target)
	h.Write([]byte{0})
	h.Write(body)
	return "fi-collector-" + hex.EncodeToString(h.Sum(nil))
}

// post sends body, holding rows rows, until TrajectDB confirms it, refuses it
// for good, or the attempts or ctx run out. It returns the attempts made.
// unavailable reports that it gave up because the server kept failing or ctx
// ended, not because of this body. retried, when not nil, counts the retries.
func (w *Writer) post(ctx context.Context, target string, body []byte, rows int, p policy) (attempts int, unavailable bool, err error) {
	key := idempotencyKey(target, body)
	var lastErr error
	for attempts < p.attempts {
		if attempts > 0 {
			if p.retried != nil {
				p.retried()
			}
			if err := w.sleepBackoff(ctx, attempts, lastErr); err != nil {
				// Joined, so the status that led here is not lost.
				return attempts, true, errors.Join(lastErr, err)
			}
		}
		attempts++
		attemptCtx, cancel := ctx, context.CancelFunc(func() {})
		if p.attemptTimeout > 0 {
			attemptCtx, cancel = context.WithTimeout(ctx, p.attemptTimeout)
		}
		status, err := w.doRequest(attemptCtx, target, key, body, rows)
		cancel()
		if err == nil {
			return attempts, false, nil
		}
		lastErr = err
		if status == http.StatusOK {
			// An answer that does not say "OK <rows>" does not prove that no
			// row was stored. Keep the rows, but do not send them again.
			return attempts, false, fmt.Errorf("tdbwriter: insert not confirmed; reconcile canonical source before replay: %w", err)
		}
		var se *StatusError
		if errors.As(err, &se) && !se.Retryable() {
			return attempts, false, fmt.Errorf("tdbwriter: non-retryable status %d: %w", status, err)
		}
	}
	return attempts, true, lastErr
}

// policy is how an insert is tried.
type policy struct {
	attempts int
	// attemptTimeout bounds each attempt (0: the HTTP client's timeout only).
	attemptTimeout time.Duration
	retried        func()
}

// doRequest issues one insert. It returns the HTTP status (0 without a
// response) and nil only when TrajectDB confirmed all rows.
func (w *Writer) doRequest(ctx context.Context, target, key string, body []byte, rows int) (int, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(body))
	if err != nil {
		return 0, err
	}
	if err := w.applyAuth(req); err != nil {
		return 0, err
	}
	req.Header.Set("Content-Type", "application/x-ndjson")
	req.Header.Set("Idempotency-Key", key)
	waitForBodies := trackRequestBodies(req)
	defer func() {
		// An early response can finish before the upload. Stop outstanding
		// transport work, then retain ownership until every body is closed.
		cancel()
		waitForBodies()
	}()

	resp, err := w.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
		return resp.StatusCode, newStatusError(resp, b, w.clock())
	}
	// The body is read to its end and must be exactly the confirmation. Never
	// put it in an error: an unexpected one can quote the rows.
	const maxResponse = 4096
	b, readErr := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
	if readErr != nil {
		return resp.StatusCode, fmt.Errorf("TrajectDB HTTP %d: %w", resp.StatusCode, ErrInterrupted)
	}
	if len(b) > maxResponse || (resp.ContentLength >= 0 && int64(len(b)) != resp.ContentLength) {
		return resp.StatusCode, fmt.Errorf("TrajectDB HTTP %d: incomplete or oversized insert response", resp.StatusCode)
	}
	if got, ok := confirmedRows(b); !ok {
		return resp.StatusCode, fmt.Errorf("TrajectDB HTTP %d: insert response is not a confirmation", resp.StatusCode)
	} else if got != rows {
		return resp.StatusCode, fmt.Errorf("TrajectDB HTTP %d: insert confirmed %d of %d rows", resp.StatusCode, got, rows)
	}
	return resp.StatusCode, nil
}

// confirmedRows reads the answer to an insert, "OK <rows>".
func confirmedRows(body []byte) (int, bool) {
	n, ok := strings.CutPrefix(strings.TrimSpace(string(body)), "OK ")
	if !ok {
		return 0, false
	}
	rows, err := strconv.Atoi(n)
	return rows, err == nil && rows >= 0
}

// sleepBackoff waits before retry number attempt: exponential backoff with full
// jitter (https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/),
// and at least the Retry-After of the last answer. MaxBackoff bounds both, so a
// server cannot park a drain, and the rows it holds, for longer. It returns
// ctx's error as soon as ctx ends, so the caller can tell a budget that ran out
// from a server that kept failing.
func (w *Writer) sleepBackoff(ctx context.Context, attempt int, last error) error {
	base := w.cfg.MaxBackoff
	if shift := attempt - 1; shift < 32 && w.cfg.InitialBackoff<<shift>>shift == w.cfg.InitialBackoff {
		base = min(base, w.cfg.InitialBackoff<<shift)
	}
	w.rngMu.Lock()
	d := time.Duration(w.rng.Int63n(int64(base)))
	w.rngMu.Unlock()
	var se *StatusError
	if errors.As(last, &se) {
		d = max(d, min(se.RetryAfter, w.cfg.MaxBackoff))
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Query runs one read-only statement, with params bound to its {name:Type}
// placeholders, and returns the whole answer in the statement's FORMAT. An
// answer past limit bytes is an error. A SELECT of a column the table does not
// have answers null, not an error: check what comes back.
func (w *Writer) Query(ctx context.Context, sql string, params map[string]string, limit int) ([]byte, error) {
	q := url.Values{"readonly": {"1"}}
	for name, value := range params {
		q.Set("param_"+name, value)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, w.endpoint(q), strings.NewReader(sql))
	if err != nil {
		return nil, errors.New("tdbwriter: build query request")
	}
	if err := w.applyAuth(req); err != nil {
		return nil, err
	}
	resp, err := w.client.Do(req)
	if err != nil {
		// The URL holds the bound values: keep only the cause.
		var ue *url.Error
		if errors.As(err, &ue) {
			err = ue.Err
		}
		return nil, fmt.Errorf("tdbwriter: query failed: %w", err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, int64(limit)+1))
	if err != nil {
		return nil, fmt.Errorf("tdbwriter: query response interrupted: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, newStatusError(resp, body, w.clock())
	}
	if len(body) > limit {
		return nil, errors.New("tdbwriter: query response exceeded its limit")
	}
	return body, nil
}

// StringArray renders ids as an Array(String) parameter.
func StringArray(ids []string) string {
	var b strings.Builder
	b.WriteByte('[')
	for i, id := range ids {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteByte('\'')
		b.WriteString(stringLiteral.Replace(id))
		b.WriteByte('\'')
	}
	b.WriteByte(']')
	return b.String()
}

var stringLiteral = strings.NewReplacer(`\`, `\\`, `'`, `\'`)

// StringValue renders v as a String parameter: TrajectDB decodes backslash
// escapes in it.
func StringValue(v string) string { return strings.ReplaceAll(v, `\`, `\\`) }
