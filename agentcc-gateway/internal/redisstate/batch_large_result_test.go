package redisstate

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A batch with answers larger than DefaultBatchMaxCallBytes ends, and every
// replica reads them whole. A provider's answer is read up to 10 MiB.
func TestABatchWithLargeAnswersEnds(t *testing.T) {
	connect, prefix := batchStoreTestRedis(t)
	main, peer := connect(), connect()
	hook := &batchTransferHook{t: t}
	main.Redis().AddHook(hook)
	peer.Redis().AddHook(hook)
	store := NewBatchStore(main.WithOwnBreaker(), prefix)
	sizes := map[string]int{"small": 10, "under one call": 900 << 10, "over one call": 1536 << 10, "largest": 10 << 20}
	runs := batch.NewProcessor(func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		content, err := json.Marshal(strings.Repeat("a", sizes[req.Model]))
		return &models.ChatCompletionResponse{Model: req.Model, Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: content}}}}, nil, err
	}, batch.WithSharedStore(store, "replica-a"))
	t.Cleanup(runs.Stop)
	other := batch.NewProcessor(nil, batch.WithSharedStore(NewBatchStore(peer.WithOwnBreaker(), prefix), "replica-b"))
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
		if read == nil {
			t.Fatalf("on %s replica the batch was unavailable", name)
		}
		if status := read.GetStatus(); status != "completed" {
			t.Fatalf("on %s replica the batch reads %q, want completed", name, status)
		}
		seen := make(map[string]bool)
		if _, _, err := read.EachResult(t.Context(), func(text []byte) error {
			var result batch.Result
			if err := json.Unmarshal(text, &result); err != nil || result.Status != "success" || result.Response == nil {
				t.Fatalf("on %s replica item %d reads %q, %v", name, result.Index, result.Status, err)
			}
			model := result.Response.Model
			var content string
			if size, ok := sizes[model]; !ok || seen[model] || len(result.Response.Choices) != 1 ||
				json.Unmarshal(result.Response.Choices[0].Message.Content, &content) != nil || content != strings.Repeat("a", size) {
				t.Fatalf("on %s replica the answer for %q differs", name, model)
			}
			seen[model] = true
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		if len(seen) != len(sizes) {
			t.Fatalf("on %s replica got %d answers, want %d", name, len(seen), len(sizes))
		}
	}
	if hook.writes.Load() < 10 || hook.reads.Load() < 10 || !main.Available() {
		t.Fatalf("large commands sent %d, received %d, main available %v", hook.writes.Load(), hook.reads.Load(), main.Available())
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

func TestReplicatedBatchTransferSizes(t *testing.T) {
	for _, size := range []int{batch.RedisBodyBytes - 1, batch.RedisBodyBytes, batch.RedisBodyBytes + 1, 1 << 20, 1536 << 10, 10 << 20} {
		t.Run(strconv.Itoa(size), func(t *testing.T) {
			connect, prefix := batchStoreTestRedis(t)
			main, peer := connect(), connect()
			writer, reader := batch.NewRedisStore(main.WithOwnBreaker(), prefix), batch.NewRedisStore(peer.WithOwnBreaker(), prefix)
			hook := &batchTransferHook{t: t}
			main.Redis().AddHook(hook)
			peer.Redis().AddHook(hook)
			ctx, id := t.Context(), "batch-replicated"
			// Size the serialized array exactly. Each individual request can fit
			// even when the whole array crosses the boundary.
			requests := []*models.ChatCompletionRequest{{Model: "a"}, {Model: "b"}}
			result := &batch.Result{Status: "success", Response: &models.ChatCompletionResponse{ID: "r"}, Cost: 0.25, CostKnown: true}
			encode := func(v any) []byte {
				t.Helper()
				raw, err := json.Marshal(v)
				if err != nil {
					t.Fatal(err)
				}
				return raw
			}
			padding := size - len(encode(requests))
			requests[0].Model += strings.Repeat("a", padding/2)
			requests[1].Model += strings.Repeat("b", padding-padding/2)
			result.Response.ID += strings.Repeat("x", size-len(encode(result)))
			want := encode(result)
			if len(encode(requests)) != size || len(want) != size {
				t.Fatal("incorrect fixture size")
			}
			m := batch.Meta{ID: id, Owner: testBatchOrg, Status: "processing", Total: 2, CreatedAt: time.Now()}
			if err := writer.Create(ctx, m, requests, time.Hour); err != nil {
				t.Fatal(err)
			}
			if _, err := reader.Claim(ctx, id, "other", time.Minute); !errors.Is(err, batch.ErrNotFound) {
				t.Fatalf("claim before confirmation = %v", err)
			}
			got, err := reader.Requests(ctx, id)
			if err != nil || len(got) != 2 || got[0].Model != requests[0].Model || got[1].Model != requests[1].Model {
				t.Fatalf("request array differs, %v", err)
			}
			if err := writer.Confirm(ctx, id); err != nil {
				t.Fatal(err)
			}
			l, err := writer.Claim(ctx, id, "executor", time.Minute)
			if err != nil {
				t.Fatal(err)
			}
			if err := writer.SetResult(ctx, l, 0, result, time.Hour); err != nil {
				t.Fatal(err)
			}
			if err := writer.SetResult(ctx, l, 0, &batch.Result{Status: "error"}, time.Hour); err != nil {
				t.Fatal(err)
			}
			if err := writer.SetResult(ctx, l, 1, &batch.Result{Index: 1, Status: "success"}, time.Hour); err != nil {
				t.Fatal(err)
			}
			if err := writer.Renew(ctx, l, time.Minute, time.Hour); err != nil {
				t.Fatal(err)
			}
			if err := writer.Finish(ctx, l, time.Now(), 10*time.Minute); err != nil {
				t.Fatal(err)
			}
			if _, err := reader.Requests(ctx, id); !errors.Is(err, batch.ErrNotFound) {
				t.Fatalf("terminal requests = %v", err)
			}
			meta, err := reader.Meta(ctx, id)
			if err != nil || meta.CompletedAt == nil || meta.Status != "completed" || meta.Counts.Completed != 2 || meta.Counts.Failed != 0 {
				t.Fatalf("terminal metadata = %+v, %v", meta, err)
			}
			values, next, err := reader.Results(ctx, id, 0, 2)
			if err != nil || next < 1 || !bytes.Equal(values[0], want) {
				t.Fatalf("read %d of %d bytes, %v", len(values[0]), size, err)
			}
			if next == 1 {
				values, next, err = reader.Results(ctx, id, next, 2)
			}
			if err != nil || next != 2 || len(values[1]) == 0 {
				t.Fatalf("second result up to %d, %v", next, err)
			}
			// Exercise the listing fallback with the same reply budget.
			if err := peer.Redis().HDel(ctx, prefix+"{"+id+"}:meta", "count_completed").Err(); err != nil {
				t.Fatal(err)
			}
			if rows, err := reader.List(ctx, testBatchOrg); err != nil || len(rows) != 1 || rows[0].Counts.Completed != 2 {
				t.Fatalf("listing without counters = %+v, %v", rows, err)
			}
			if size > batch.RedisBodyBytes {
				key := prefix + "{" + id + "}:res:parts"
				if ttl := peer.Redis().PTTL(ctx, key).Val(); ttl < 9*time.Minute || ttl > 10*time.Minute {
					t.Fatalf("finished result parts retained for %s", ttl)
				}
			}
			if hook.writes.Load() < 2 || hook.reads.Load() < 2 || !main.Available() {
				t.Fatalf("large commands sent %d, received %d, main available %v", hook.writes.Load(), hook.reads.Load(), main.Available())
			}
		})
	}
}

func TestReplicatedBatchInterruptedTransfers(t *testing.T) {
	connect, prefix := batchStoreTestRedis(t)
	main, peer := connect(), connect()
	writer, reader := batch.NewRedisStore(main.WithOwnBreaker(), prefix), batch.NewRedisStore(peer.WithOwnBreaker(), prefix)
	ctx, id := t.Context(), "batch-retry"
	m := batch.Meta{ID: id, Owner: testBatchOrg, Status: "processing", Total: 1, CreatedAt: time.Now()}
	requests := []*models.ChatCompletionRequest{{Model: strings.Repeat("a", 1536<<10)}}
	fail := func() error { return errors.New("interrupted transfer") }
	hook := &batchTransferHook{t: t, afterWrite: fail}
	main.Redis().AddHook(hook)
	var storeErr *batch.StoreError
	if err := writer.Create(ctx, m, requests, time.Hour); !errors.As(err, &storeErr) {
		t.Fatalf("interrupted Create = %v", err)
	}
	if _, err := reader.Meta(ctx, id); !errors.Is(err, batch.ErrNotFound) {
		t.Fatalf("partial metadata = %v", err)
	}
	if _, err := reader.Requests(ctx, id); !errors.Is(err, batch.ErrNotFound) {
		t.Fatalf("partial requests = %v", err)
	}
	hook.afterWrite = nil
	if err := writer.Create(ctx, m, requests, time.Hour); err != nil {
		t.Fatal(err)
	}
	if err := writer.Confirm(ctx, id); err != nil {
		t.Fatal(err)
	}
	if err := reader.Create(ctx, m, []*models.ChatCompletionRequest{{Model: "replacement"}}, time.Hour); !errors.Is(err, batch.ErrBatchExists) {
		t.Fatalf("duplicate = %v", err)
	}
	if got, err := reader.Requests(ctx, id); err != nil || len(got) != 1 || got[0].Model != requests[0].Model {
		t.Fatalf("accepted array changed, %v", err)
	}
	l, err := writer.Claim(ctx, id, "executor", time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	result := &batch.Result{Status: "success", RequestID: strings.Repeat("r", 1536<<10)}
	hook.afterWrite = fail
	if err := writer.SetResult(ctx, l, 0, result, time.Hour); !errors.As(err, &storeErr) {
		t.Fatalf("interrupted SetResult = %v", err)
	}
	if partial, _, err := reader.Results(ctx, id, 0, 1); err != nil || len(partial) != 0 {
		t.Fatalf("partial results = %d, %v", len(partial), err)
	}
	hook.afterWrite = func() error { return reader.Release(ctx, l) }
	if err := writer.SetResult(ctx, l, 0, result, time.Hour); !errors.Is(err, batch.ErrLeaseLost) {
		t.Fatalf("stale SetResult = %v", err)
	}
	if meta, err := reader.Meta(ctx, id); err != nil || meta.Counts.Completed != 0 {
		t.Fatalf("unpublished result counted, %v", err)
	}
	next, err := reader.Claim(ctx, id, "other", time.Minute)
	if err != nil || next.Fence <= l.Fence {
		t.Fatalf("takeover = %+v, %v", next, err)
	}
	if err := reader.SetResult(ctx, next, 0, result, time.Hour); err != nil {
		t.Fatal(err)
	}
	want, err := json.Marshal(result)
	if err != nil {
		t.Fatal(err)
	}
	if got, _, err := writer.Results(ctx, id, 0, 1); err != nil || !bytes.Equal(got[0], want) {
		t.Fatalf("takeover read %d bytes, %v", len(got[0]), err)
	}
	if !main.Available() {
		t.Fatal("main circuit opened")
	}
}
