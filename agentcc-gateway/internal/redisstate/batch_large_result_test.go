package redisstate

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A batch with answers larger than DefaultBatchMaxCallBytes ends, and every
// replica reads them whole. A provider's answer is read up to 10 MiB.
func TestABatchWithLargeAnswersEnds(t *testing.T) {
	store, _, _ := newTestBatchStore(t)
	sizes := map[string]int{"small": 10, "under one call": 900 << 10, "over one call": 1536 << 10, "largest": 10 << 20}
	runs := batch.NewProcessor(func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		content, err := json.Marshal(strings.Repeat("a", sizes[req.Model]))
		return &models.ChatCompletionResponse{Model: req.Model, Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: content}}}}, nil, err
	}, batch.WithSharedStore(store, "replica-a"))
	t.Cleanup(runs.Stop)
	other := batch.NewProcessor(nil, batch.WithSharedStore(store, "replica-b"))
	t.Cleanup(other.Stop)

	var requests []*models.ChatCompletionRequest
	for model := range sizes {
		requests = append(requests, &models.ChatCompletionRequest{Model: model})
	}
	b, err := runs.SubmitFor(requests, len(requests), "", batch.Caller{OrgID: testBatchOrg})
	if err != nil {
		t.Fatal(err)
	}
	for name, replica := range map[string]*batch.Processor{"its own": runs, "another": other} {
		var read *batch.Batch
		for deadline := time.Now().Add(time.Minute); time.Now().Before(deadline); time.Sleep(50 * time.Millisecond) {
			// A slow machine can miss the time of one read.
			if read, err = replica.GetFor(b.ID, testBatchOrg); err == nil && read.GetStatus() != "processing" {
				break
			}
		}
		if err != nil {
			t.Fatal(err)
		}
		if status := read.GetStatus(); status != "completed" {
			t.Fatalf("on %s replica the batch reads %q, want completed", name, status)
		}
		if _, _, err := read.EachResult(t.Context(), func(text []byte) error {
			var result batch.Result
			if err := json.Unmarshal(text, &result); err != nil || result.Status != "success" || result.Response == nil {
				t.Fatalf("on %s replica item %d reads %q, %v", name, result.Index, result.Status, err)
			}
			if got, want := len(result.Response.Choices[0].Message.Content), sizes[result.Response.Model]+2; got != want {
				t.Errorf("on %s replica the answer of %q has %d bytes, want %d", name, result.Response.Model, got, want)
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	}
}

// Only an answer of Redis is a refusal: the owner gives a result up for it.
func TestOnlyAnAnswerOfRedisRefusesASave(t *testing.T) {
	store, client, _ := newTestBatchStore(t)
	const id = "batch-refused"
	if err := store.Create(t.Context(), id, testBatchOrg, "a", []byte(`{"status":"processing"}`), time.Minute, time.Minute); err != nil {
		t.Fatal(err)
	}
	if err := client.rdb.Set(t.Context(), store.resultsKey(id), "not a hash", time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	save := func(ctx context.Context) error {
		_, err := store.Save(ctx, batch.Write{ID: id, OrgID: testBatchOrg, Owner: "a", Status: "processing", Record: []byte(`{"status":"processing"}`), Results: map[int][]byte{0: []byte("{}")}, TTL: time.Minute})
		return err
	}
	if err := save(t.Context()); !errors.Is(err, batch.ErrRefused) {
		t.Errorf("an answer of Redis gives %v, want ErrRefused", err)
	}
	late, cancel := context.WithDeadline(t.Context(), time.Now().Add(-time.Second))
	defer cancel()
	for range 4 { // the last one is not sent: the circuit is open
		if err := save(late); err == nil || errors.Is(err, batch.ErrRefused) {
			t.Errorf("a save without an answer gives %v, want another error", err)
		}
	}
	if err := save(t.Context()); !errors.Is(err, ErrCircuitOpen) || errors.Is(err, batch.ErrRefused) {
		t.Errorf("with the circuit open a save gives %v", err)
	}
}

// Redis took the results of a batch that runs, and has lost some of them at its end.
func TestABatchWhoseResultsRedisLostEndsWithErrors(t *testing.T) {
	for name, lost := range map[string][]string{"one": {"0"}, "all": {"0", "1"}} {
		t.Run(name, func(t *testing.T) {
			store, client, _ := newTestBatchStore(t)
			last := make(chan struct{})
			p := batch.NewProcessor(func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
				if req.Model == "last" {
					<-last
					return nil, nil, errors.New("refused")
				}
				return &models.ChatCompletionResponse{Model: req.Model}, map[string]string{"cost": "0.5", "cost_known": "true"}, nil
			}, batch.WithSharedStore(store, "replica-a"))
			t.Cleanup(p.Stop)
			b, err := p.SubmitFor([]*models.ChatCompletionRequest{{Model: "first"}, {Model: "second"}, {Model: "last"}}, 3, "", batch.Caller{OrgID: testBatchOrg})
			if err != nil {
				t.Fatal(err)
			}
			wait := func(what string, done func() bool) {
				t.Helper()
				for deadline := time.Now().Add(20 * time.Second); !done(); time.Sleep(10 * time.Millisecond) {
					if time.Now().After(deadline) {
						t.Fatal(what)
					}
				}
			}
			key := store.resultsKey(b.ID)
			wait("the first results are not stored", func() bool { return client.rdb.HLen(t.Context(), key).Val() == 2 })
			time.Sleep(100 * time.Millisecond) // the owner reads the answer of Redis
			if n := client.rdb.HDel(t.Context(), key, lost...).Val(); n != int64(len(lost)) {
				t.Fatalf("%d results deleted", n)
			}
			close(last)
			var read *batch.Batch
			wait("the batch does not end", func() bool {
				read, err = p.GetFor(b.ID, testBatchOrg)
				return err == nil && read.GetStatus() != "processing"
			})
			items := 0
			status, summary, err := read.EachResult(t.Context(), func([]byte) error { items++; return nil })
			if want := map[string]string{"one": "completed", "all": "failed"}[name]; err != nil || status != want || read.GetStatus() != want || items != 3 {
				t.Errorf("it reads %s, by its record %s, with %d items, %v; want %s", status, read.GetStatus(), items, err, want)
			}
			if summary.Completed != 2-len(lost) || summary.Failed != 1+len(lost) || summary.TotalCost != 1 || read.FailedCount() != summary.Failed || read.CompletedCount() != summary.Completed {
				t.Errorf("summary %+v, record %d and %d", summary, read.CompletedCount(), read.FailedCount())
			}
			if ttl := client.rdb.PTTL(t.Context(), key).Val(); ttl <= 0 {
				t.Errorf("the results have no end: %s", ttl)
			}
		})
	}
}
