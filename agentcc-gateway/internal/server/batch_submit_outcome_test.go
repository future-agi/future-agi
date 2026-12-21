package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// confirmFailingBatchStore writes and registers a batch, then fails every
// confirm; its discard answers discardErr. Anything else would panic through
// the nil embedded store, which the test must not reach.
type confirmFailingBatchStore struct {
	batch.ReplicatedStore
	discardErr error
}

func (confirmFailingBatchStore) Create(context.Context, batch.Meta, []*models.ChatCompletionRequest, time.Duration) error {
	return nil
}
func (confirmFailingBatchStore) Register(context.Context, string, time.Duration) error { return nil }
func (confirmFailingBatchStore) Confirm(context.Context, string) error {
	return &batch.StoreError{Op: "confirm"}
}
func (confirmFailingBatchStore) Unleased(context.Context) ([]string, error) { return nil, nil }
func (s confirmFailingBatchStore) Discard(context.Context, string, time.Time, time.Duration) error {
	return s.discardErr
}

// createFailingBatchStore fails every create without writing anything, as a
// store error does; its discard answers discardErr, and a read of the batch
// fails. Anything else would panic through the nil embedded store, which the
// test must not reach.
type createFailingBatchStore struct {
	batch.ReplicatedStore
	discardErr error
}

func (createFailingBatchStore) Create(context.Context, batch.Meta, []*models.ChatCompletionRequest, time.Duration) error {
	return &batch.StoreError{Op: "create"}
}
func (createFailingBatchStore) Unleased(context.Context) ([]string, error) { return nil, nil }
func (s createFailingBatchStore) Discard(context.Context, string, time.Time, time.Duration) error {
	return s.discardErr
}
func (createFailingBatchStore) Meta(context.Context, string) (*batch.Meta, error) {
	return nil, &batch.StoreError{Op: "meta"}
}

// A submit with an Idempotency-Key whose create fails may name a batch that an
// earlier submit under the key had accepted, which may be running. It answers
// 503 "try again" only when the discard was applied, and otherwise 202
// outcome_unknown with the key's batch id. Without a key the id is new to the
// submit and was never confirmed, so the answer stays 503.
func TestKeyedBatchSubmitWhoseCreateFailsAnswers503OnlyWhenTheDiscardWasApplied(t *testing.T) {
	discardFailed := &batch.StoreError{Op: "discard", CircuitOpen: true}
	for _, tc := range []struct {
		name       string
		key        string
		discardErr error
		want       int
	}{
		{"keyed, discard applied", "order-1", nil, http.StatusServiceUnavailable},
		{"keyed, nothing to discard", "order-1", batch.ErrNotFound, http.StatusAccepted},
		{"keyed, discard refused", "order-1", batch.ErrNotDiscarded, http.StatusAccepted},
		{"keyed, discard failed", "order-1", discardFailed, http.StatusAccepted},
		{"no key, discard failed", "", discardFailed, http.StatusServiceUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := asyncNetworkTestServer(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}, nil, nil, false)
			proc := batch.NewSharedProcessor(nil, createFailingBatchStore{discardErr: tc.discardErr}, batch.WithKeyStore(s.keyStore, true))
			t.Cleanup(proc.Stop)
			s.batchProcessor = proc

			code, body := postBatch(t, s, tc.key, `{"requests":[{"model":"m"}]}`)
			if code != tc.want {
				t.Fatalf("status %d, want %d: %v", code, tc.want, body)
			}
			if tc.want == http.StatusServiceUnavailable {
				if _, has := body["batch_id"]; has || body["error"] != "batch store unavailable, try again" {
					t.Fatalf("body = %v, want the try-again answer with no batch id", body)
				}
				return
			}
			id, _ := body["batch_id"].(string)
			if body["status"] != "outcome_unknown" || !strings.HasPrefix(id, "batch-") {
				t.Fatalf("body = %v, want outcome_unknown with the key's batch id", body)
			}
			if msg, _ := body["error"].(string); strings.Contains(msg, "try again") {
				t.Fatalf("an unknown outcome tells the caller to try again: %v", body)
			}
		})
	}
}

// A submit whose acceptance cannot be confirmed answers 503 "try again" with no
// batch id only when the discard ended the never-accepted batch. Any other
// discard outcome (refused because the batch was accepted or ran, not found, or
// the store unreachable) answers 202 outcome_unknown with the batch id, so the
// caller reads the batch instead of submitting it a second time.
func TestBatchSubmitAnswers503OnlyWhenTheDiscardWasApplied(t *testing.T) {
	for _, tc := range []struct {
		name       string
		discardErr error
		want       int
	}{
		{"discard applied", nil, http.StatusServiceUnavailable},
		{"discard refused", batch.ErrNotDiscarded, http.StatusAccepted},
		{"batch not found", batch.ErrNotFound, http.StatusAccepted},
		{"discard failed", &batch.StoreError{Op: "discard", CircuitOpen: true}, http.StatusAccepted},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := asyncNetworkTestServer(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}, nil, nil, false)
			proc := batch.NewSharedProcessor(nil, confirmFailingBatchStore{discardErr: tc.discardErr}, batch.WithKeyStore(s.keyStore, true))
			t.Cleanup(proc.Stop)
			s.batchProcessor = proc
			prepareBatch733(t, s)

			const bodyJSON = `{"requests":[{"model":"m"}]}`
			r := httptest.NewRequest("POST", "/-/batches", strings.NewReader(bodyJSON))
			r.RemoteAddr = "192.0.2.10:1234"
			signBatch733(s, r, bodyJSON)
			w := httptest.NewRecorder()
			s.submitBatchHandler(w, r)

			if w.Code != tc.want {
				t.Fatalf("status %d, want %d: %s", w.Code, tc.want, w.Body.String())
			}
			var body map[string]interface{}
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
				t.Fatalf("the response is not JSON: %v", err)
			}
			id, _ := body["batch_id"].(string)
			if tc.want == http.StatusServiceUnavailable {
				if _, has := body["batch_id"]; has {
					t.Fatalf("the resubmit answer carries a batch id: %s", w.Body.String())
				}
				if body["error"] != "batch store unavailable, try again" {
					t.Fatalf("body = %s, want the try-again answer", w.Body.String())
				}
				return
			}
			if body["status"] != "outcome_unknown" || !strings.HasPrefix(id, "batch-") {
				t.Fatalf("body = %s, want outcome_unknown with the batch id", w.Body.String())
			}
			if strings.Contains(w.Body.String(), "try again") {
				t.Fatalf("an unknown outcome tells the caller to try again: %s", w.Body.String())
			}
		})
	}
}
