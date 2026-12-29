package responses

import (
	"context"
	"os"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
)

func TestTakePayer_GivesItOnce(t *testing.T) {
	memory := NewStore(time.Hour)
	folder, _ := openDirStore(t, t.TempDir(), time.Hour)
	replicas := map[string][2]*Store{"memory": {memory, memory}, "folder": {folder, folder}}
	if addr := os.Getenv("TEST_REDIS_ADDR"); addr != "" {
		client, prefix := batchtest.RedisNamespace(t, addr)
		replicas["redis"] = [2]*Store{NewRedisStore(client, prefix, time.Hour), NewRedisStore(client, prefix, time.Hour)}
	}
	refresh := func(context.Context) ([]byte, error) { return nil, nil }
	for name, r := range replicas {
		t.Run(name, func(t *testing.T) {
			a, b := r[0], r[1]
			put := func(id, payer string, refresh func(context.Context) ([]byte, error)) *StoredResponse {
				t.Helper()
				if ok, err := a.PutBackgroundErr(id, "org", "binding", "openai", []byte("queued"), []byte(payer), refresh); !ok || err != nil {
					t.Fatalf("put = (%v, %v)", ok, err)
				}
				return b.Get(id, "org")
			}
			take := func(s *Store, r *StoredResponse) string {
				t.Helper()
				payer, err := s.TakePayerErr(r)
				if err != nil {
					t.Fatal(err)
				}
				return string(payer)
			}

			queued := put("many", "payer", refresh)
			var wg sync.WaitGroup
			var taken atomic.Int32
			for i := range 20 {
				wg.Go(func() {
					if payer, err := r[i%2].TakePayerErr(queued); err != nil {
						t.Error(err)
					} else if string(payer) == "payer" {
						taken.Add(1)
					} else if payer != nil {
						t.Errorf("payer = %q", payer)
					}
				})
			}
			wg.Wait()
			if taken.Load() != 1 {
				t.Errorf("20 calls took the payer %d times, want once", taken.Load())
			}

			// The poll after the take still stores its answer.
			if done := a.Update(queued, []byte("completed"), false); done == nil || string(done.Body) != "completed" {
				t.Errorf("update after the take = %+v", done)
			}

			// A poll that finds the answer unfinished keeps the payer.
			running := a.Update(put("running", "payer", refresh), []byte("in_progress"), true)
			if got := take(b, running); got != "payer" {
				t.Errorf("payer after an unfinished poll = %q", got)
			}

			if got := take(a, put("final", "payer", nil)); got != "" {
				t.Errorf("a final answer kept the payer %q", got)
			}
			deleted := put("deleted", "payer", refresh)
			a.Delete("deleted", "org")
			if got := take(b, deleted); got != "" {
				t.Errorf("a deleted response gave the payer %q", got)
			}
			replaced := put("replaced", "first", refresh)
			time.Sleep(time.Millisecond)
			second := put("replaced", "second", refresh)
			if got := take(b, replaced); got != "" {
				t.Errorf("a replaced response gave the payer %q", got)
			}
			if got := take(b, second); got != "second" {
				t.Errorf("payer of the new response = %q", got)
			}
		})
	}
}
