package a2a

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// No turn is held while the store saves a task, and its lease is renewed until its text
// is made.
func TestATaskIsSavedAfterItsTurn(t *testing.T) {
	var steps []string
	step := func(name string) func() { return func() { steps = append(steps, name) } }
	r := newRedisTaskStore(nil, "test:")
	r.exec = func(func(redis.UniversalClient) error) error { step("save")(); return nil }
	ctx := answer.WithTurns(t.Context(), func(int) func() { step("turn")(); return step("turn ends") })
	answer.InTurn(ctx, 1<<20, func() {}) // the answer of the model
	steps = nil

	if err := (&syncTaskStore{redis: r}).StoreUnlessCanceledErr(ctx, &Task{ID: "t"}, taskLease{}, step("renewal stops")); err != nil {
		t.Fatal(err)
	}
	if want := []string{"turn", "turn ends", "renewal stops", "save"}; !slices.Equal(steps, want) {
		t.Errorf("steps = %v, want %v", steps, want)
	}
}

// A task whose result waits for its turn longer than the lease lasts is saved, also when
// the time of its run ends meanwhile.
func TestALeaseIsRenewedWhileItsTaskWaits(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR required")
	}
	for _, ends := range []bool{false, true} {
		t.Run(fmt.Sprintf("the run ends: %v", ends), func(t *testing.T) {
			t.Parallel()
			client, prefix := batchtest.RedisNamespace(t, addr)
			redisNow := func() time.Time {
				now, err := client.Redis().Time(context.Background()).Result()
				if err != nil {
					t.Fatal(err)
				}
				return now
			}
			text, _ := json.Marshal(strings.Repeat("a", answer.SmallText))
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			var turns atomic.Int32
			ctx = answer.WithTurns(ctx, func(int) func() {
				if turns.Add(1) == 3 { // the turn of the save
					if ends {
						cancel()
					}
					for end := redisNow().Add(4 * time.Second); redisNow().Before(end); time.Sleep(10 * time.Millisecond) {
					}
				}
				return func() {}
			})
			s := NewServer(CardConfig{Name: "test-a2a"}, NewRegistry(nil), WithRedisTasks(client, prefix), WithLeaseTTL(3*time.Second),
				WithChatCompletionExecutor(func(ctx context.Context, _ string, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
					answer.InTurn(ctx, len(text), func() {})
					return &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Content: text}}}}, nil
				}))
			defer s.Close()
			task := &Task{ID: "t", Status: TaskStatus{State: TaskStatusWorking}}
			lease, err := s.tasks.ClaimLease(task, s.ownerID, s.leaseTTL)
			if err != nil {
				t.Fatal(err)
			}
			s.runMessageSendWithPipelineLeased(ctx, "", task, "hi", MessageSendParams{Metadata: json.RawMessage(`{"model":"m"}`)}, lease)

			got, ok, err := s.tasks.GetErr("t")
			if err != nil || !ok || got.Status.State != TaskStatusCompleted || len(got.Artifacts) != 1 || turns.Load() != 3 {
				t.Errorf("after %d turns, task = %.300v, %v, %v, want it completed after 3", turns.Load(), got, ok, err)
			}
		})
	}
}
