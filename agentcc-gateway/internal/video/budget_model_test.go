package video_test

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"strings"
	"testing"
	"time"

	video "github.com/futureagi/agentcc-gateway/internal/video"
	"github.com/futureagi/agentcc-gateway/internal/video/storetest"
	"github.com/redis/go-redis/v9"
)

// A job books its money under one name from its reservation to its end: the
// short one at the budgets of the config file, the full one at an org's.

const fullName, shortName = "byteplus/clip", "clip"

var bothBudgets = []video.BudgetReservation{
	{Level: "key", Key: "ci", Period: "total", Limit: 10},
	{Global: true, Level: "global_key", Key: "ci", Period: "total", Limit: 10},
}

func clipJob() *video.VideoJob {
	j := storetest.Job(video.NewID(), "org")
	j.Model, j.ReservedMicros = fullName, 2_000_000
	return j
}

func acceptRequest(j *video.VideoJob, scopes []video.BudgetReservation) video.AcceptRequest {
	return video.AcceptRequest{Job: j, Operation: "submit", IdempotencyKey: j.ID, Reservations: scopes}
}

type modelSpend interface {
	GetSpend(org, level, key, period string) (float64, map[string]float64, bool)
}

func wantSpend(t *testing.T, b modelSpend, org, level string, want map[string]float64) {
	t.Helper()
	_, got, ok := b.GetSpend(org, level, "ci", "total")
	maps.DeleteFunc(got, func(_ string, usd float64) bool { return usd == 0 })
	if !ok || !maps.Equal(got, want) {
		t.Errorf("%s holds %v, want %v", level, got, want)
	}
}

// An older gateway saves a job only if it writes the reservations back exactly
// as they are stored, so nothing new may be stored with them.
func TestStoredReservationsKeepTheirForm(t *testing.T) {
	c, b, prefix := redisFixture(t)
	s := video.NewRedisStore(c, video.StoreOptions{Prefix: prefix, Budget: b})
	j := clipJob()
	if _, err := s.Accept(context.Background(), acceptRequest(j, bothBudgets)); err != nil {
		t.Fatal(err)
	}
	const want = `[{"Level":"key","Key":"ci","Period":"total","Limit":10,"ModelLimit":0},{"Global":true,"Level":"global_key","Key":"ci","Period":"total","Limit":10,"ModelLimit":0}]`
	got, err := c.Redis().HGet(context.Background(), prefix+"job:"+j.ID, "reservations_json").Result()
	if err != nil || got != want {
		t.Errorf("stored %s (%v), want %s", got, err, want)
	}
}

func TestBudgetModelOfAStoredJobDoesNotChange(t *testing.T) {
	c, b, prefix := redisFixture(t)
	for name, s := range map[string]video.Store{
		"redis":  video.NewRedisStore(c, video.StoreOptions{Prefix: prefix, Budget: b}),
		"memory": video.NewMemoryStoreWithOptions(video.StoreOptions{Budget: b}),
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := s.Accept(context.Background(), acceptRequest(clipJob(), bothBudgets)); err != nil {
				t.Fatal(err)
			}
			claims, err := s.ClaimSubmit(context.Background(), "worker", time.Minute, 1)
			if err != nil || len(claims) != 1 {
				t.Fatal(claims, err)
			}
			j := claims[0].Job
			if j.BudgetModel != shortName {
				t.Fatalf("stored name %q, want %q", j.BudgetModel, shortName)
			}
			j.Phase = video.PhaseCalling
			j.BudgetModel = "other"
			if s.Save(context.Background(), j, claims[0].Lease) == nil {
				t.Error("saved a job with another name for its budgets")
			}
			j.BudgetModel = shortName
			if err := s.Save(context.Background(), j, claims[0].Lease); err != nil {
				t.Error(err)
			}
		})
	}
}

// A crash between the reservation and the job gives back under the name that was
// reserved, also when an older gateway reserved it: its intent has no name.
func TestCrashedReservationIsGivenBackUnderItsOwnName(t *testing.T) {
	for _, older := range []bool{false, true} {
		t.Run(fmt.Sprintf("older gateway %t", older), func(t *testing.T) {
			c, b, prefix := redisFixture(t)
			now := time.Now().UTC()
			s := video.NewRedisStore(c, video.StoreOptions{Prefix: prefix, Budget: b, Now: func() time.Time { return now }})
			c.Redis().AddHook(&reservationCrashHook{prefix: prefix + "budget:", remaining: 2})
			j := clipJob()
			func() {
				defer func() {
					if recover() != "reservation-crash" {
						t.Fatal("failpoint not reached")
					}
				}()
				_, _ = s.Accept(context.Background(), acceptRequest(j, bothBudgets))
			}()
			wantSpend(t, b, "org", "key", map[string]float64{fullName: 2})
			wantSpend(t, b, "", "global_key", map[string]float64{shortName: 2})
			if older {
				bookAsOlderGateway(t, c.Redis(), prefix)
				key := prefix + "reservation:" + j.ID
				intent, err := c.Redis().Get(context.Background(), key).Result()
				without := strings.Replace(intent, `,"BudgetModel":"clip"`, "", 1)
				if err != nil || without == intent {
					t.Fatalf("intent %s: %v", intent, err)
				}
				c.Redis().Set(context.Background(), key, without, 0)
			}
			now = now.Add(3 * time.Minute)
			if _, err := s.GarbageCollect(); err != nil {
				t.Fatal(err)
			}
			wantSpend(t, b, "org", "key", map[string]float64{})
			wantSpend(t, b, "", "global_key", map[string]float64{})
		})
	}
}

// bookAsOlderGateway moves the config-file budget's entry to the full name.
func bookAsOlderGateway(t *testing.T, rdb redis.UniversalClient, prefix string) {
	t.Helper()
	ctx := context.Background()
	keys, err := rdb.Keys(ctx, prefix+"budget::global_key:*").Result()
	if err != nil || len(keys) != 1 {
		t.Fatal(keys, err)
	}
	amount, err := rdb.HGet(ctx, keys[0], "model:"+shortName).Result()
	if err != nil {
		t.Fatal(err)
	}
	if err := errors.Join(rdb.HDel(ctx, keys[0], "model:"+shortName).Err(), rdb.HSet(ctx, keys[0], "model:"+fullName, amount).Err()); err != nil {
		t.Fatal(err)
	}
}

// Without the Redis job store: a refusal by a later budget gives back under the
// name that was reserved.
func TestRefusedReservationIsGivenBackUnderItsOwnName(t *testing.T) {
	_, b, _ := redisFixture(t)
	s := video.NewMemoryStoreWithOptions(video.StoreOptions{Budget: b})
	if _, err := s.Accept(context.Background(), acceptRequest(clipJob(), bothBudgets)); err != nil {
		t.Fatal(err)
	}
	wantSpend(t, b, "org", "key", map[string]float64{fullName: 2})
	wantSpend(t, b, "", "global_key", map[string]float64{shortName: 2})
	full := append(append([]video.BudgetReservation(nil), bothBudgets...), video.BudgetReservation{Level: "org", Period: "total", Limit: 1})
	if _, err := s.Accept(context.Background(), acceptRequest(clipJob(), full)); !errors.Is(err, video.ErrBudgetExceeded) {
		t.Fatalf("%v, want a budget refusal", err)
	}
	wantSpend(t, b, "org", "key", map[string]float64{fullName: 2})
	wantSpend(t, b, "", "global_key", map[string]float64{shortName: 2})
}
