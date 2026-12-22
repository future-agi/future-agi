package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// brokenBatchStore fails the calls the batch handlers make. Anything else would
// panic through the nil embedded store, which the tests must not reach.
type brokenBatchStore struct {
	batch.ReplicatedStore
	err      error
	createOK bool
}

func (s brokenBatchStore) Create(context.Context, batch.Meta, []*models.ChatCompletionRequest, time.Duration) error {
	if s.createOK {
		return nil
	}
	return s.err
}
func (s brokenBatchStore) Register(context.Context, string, time.Duration) error { return s.err }
func (s brokenBatchStore) Claim(context.Context, string, string, time.Duration) (batch.Lease, error) {
	return batch.Lease{}, s.err
}
func (s brokenBatchStore) Meta(context.Context, string) (*batch.Meta, error)   { return nil, s.err }
func (s brokenBatchStore) Cancel(context.Context, string) (*batch.Meta, error) { return nil, s.err }
func (s brokenBatchStore) Unleased(context.Context) ([]string, error)          { return nil, nil }
func (s brokenBatchStore) Discard(context.Context, string, time.Time, time.Duration) error {
	return nil
}
func (s brokenBatchStore) List(context.Context, string) ([]batch.ListRow, error) {
	return nil, s.err
}

// When the shared batch store cannot be reached, the batch routes answer 503, not
// 404: the batch may well exist. A batch the store does not have is still 404.
func TestBatchRoutesAnswer503WhenTheStoreIsUnavailable(t *testing.T) {
	const detail = "dial tcp 10.0.0.5:6379: connection refused"
	for _, tc := range []struct {
		name       string
		err        error
		createOK   bool
		wantSubmit int
		wantGet    int
		wantCancel int
	}{
		{"store down", errors.New(detail), false, http.StatusServiceUnavailable, http.StatusServiceUnavailable, http.StatusServiceUnavailable},
		{"registration down", &batch.StoreError{Op: "register"}, true, http.StatusServiceUnavailable, http.StatusServiceUnavailable, http.StatusServiceUnavailable},
		{"unknown batch", batch.ErrNotFound, false, http.StatusServiceUnavailable, http.StatusNotFound, http.StatusNotFound},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := asyncNetworkTestServer(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}, nil, nil, false)
			proc := batch.NewSharedProcessor(nil, brokenBatchStore{err: tc.err, createOK: tc.createOK}, batch.WithKeyStore(s.keyStore, true))
			t.Cleanup(proc.Stop)
			s.batchProcessor = proc
			prepareBatch733(t, s)

			call := func(method, path, body string, handler func(http.ResponseWriter, *http.Request)) *httptest.ResponseRecorder {
				r := httptest.NewRequest(method, path, strings.NewReader(body))
				r.RemoteAddr = "192.0.2.10:1234"
				if method == "POST" && path == "/-/batches" {
					signBatch733(s, r, body)
				} else {
					r.Header.Set("Authorization", "Bearer "+s.cfg.Admin.Token)
					r.Header.Set(batchOwnerHeader, delegated733Org)
				}
				w := httptest.NewRecorder()
				handler(w, r)
				return w
			}
			for _, step := range []struct {
				name string
				w    *httptest.ResponseRecorder
				want int
			}{
				{"submit", call("POST", "/-/batches", `{"requests":[{"model":"m"}]}`, s.submitBatchHandler), tc.wantSubmit},
				{"get", call("GET", "/-/batches/batch-1?batch_id=batch-1", "", s.getBatchHandler), tc.wantGet},
				{"cancel", call("POST", "/-/batches/batch-1/cancel?batch_id=batch-1", "", s.cancelBatchHandler), tc.wantCancel},
			} {
				if step.w.Code != step.want {
					t.Errorf("%s: status %d, want %d: %s", step.name, step.w.Code, step.want, step.w.Body.String())
				}
				if strings.Contains(step.w.Body.String(), "10.0.0.5") {
					t.Errorf("%s: the response exposes the store's error: %s", step.name, step.w.Body.String())
				}
			}
		})
	}
}
