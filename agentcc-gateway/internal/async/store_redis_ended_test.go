package async

import (
	"context"
	"errors"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const testPayloadLimit = 3000

// limitedStore is a shared store whose records have testPayloadLimit bytes at most.
func limitedStore(t *testing.T) *Store {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"async:v1:")
	store.SetMaxPayloadBytes(testPayloadLimit)
	return store
}

func startWorker(t *testing.T, store *Store, call ProviderFunc) {
	t.Helper()
	worker := NewWorker(store, WorkerConfig{MaxWorkers: 1, ProviderFn: call})
	// Jobs here end long before a lease does, so none is reaped.
	worker.SetLeaseTiming(time.Minute, 25*time.Millisecond, time.Minute)
	worker.Start()
	t.Cleanup(func() { worker.Drain(context.Background()) })
}

func submit(t *testing.T, store *Store, job *Job) string {
	t.Helper()
	if err := store.PutErr(job); err != nil {
		t.Fatal(err)
	}
	return job.ID
}

func answerOf(size int) *models.ChatCompletionResponse {
	return &models.ChatCompletionResponse{ID: strings.Repeat("r", size), Model: "gpt-4o"}
}

// A record that is too large gives up what only the run needed before it gives up the
// answer, and none is so large that its job never ends.
func TestAnAnswerTakesTheRoomOfWhatTheRunNeeded(t *testing.T) {
	long := strings.Repeat("m", 1800)
	for _, tc := range []struct {
		name     string
		job      func(*Job)
		respMeta map[string]string
		answer   int
		code     string
	}{
		{"metadata near the limit", func(j *Job) { j.Metadata = map[string]string{"note": long} }, nil, 1800, ""},
		{"routing near the limit", func(j *Job) { j.Routing = &models.RoutingOptions{Models: []string{long}} }, nil, 1800, ""},
		{"fallback policy and key names", func(j *Job) {
			j.Routing = &models.RoutingOptions{FallbackPolicy: &models.RequestFallbackPolicy{Disabled: true}}
			j.CallerMetadataKeys = []string{long}
		}, nil, 1800, ""},
		{"response metadata over the limit", func(*Job) {}, map[string]string{"note": strings.Repeat("m", 5000)}, 1800, ""},
		{"response metadata and answer over the limit", func(*Job) {}, map[string]string{"note": strings.Repeat("m", 5000)}, 5000, "result_too_large"},
		{"metadata near the limit, answer over it", func(j *Job) { j.Metadata = map[string]string{"note": long} }, nil, 5000, "result_too_large"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := limitedStore(t)
			startWorker(t, store, func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
				return answerOf(tc.answer), tc.respMeta, nil
			})
			job := queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"})
			job.SubmitterKeyID, job.SubmitterOrgID = "key-1", "org-a"
			tc.job(job)
			got := waitForEnd(t, store, submit(t, store, job))

			if tc.code != "" {
				if got.Status != StatusFailed || got.Error == nil || got.Error.Code != tc.code || got.Error.Status != http.StatusInsufficientStorage {
					t.Errorf("%s with %+v, want failed with 507 %s", got.Status, got.Error, tc.code)
				}
			} else if got.Status != StatusCompleted || got.Response == nil || len(got.Response.ID) != tc.answer {
				t.Errorf("%s with error %+v, want the whole answer", got.Status, got.Error)
			}
			if got.Request != nil || got.Metadata != nil || got.Routing != nil || got.CallerMetadataKeys != nil {
				t.Errorf("the record still has what the run needed: %+v", got)
			}
			if got.OrgID != "org-a" || got.Principal != "org:org-a" || got.SubmitterKeyID != "key-1" || got.SubmitterOrgID != "org-a" ||
				got.EndpointType != "chat" || got.TTL != time.Hour || !got.CreatedAt.Equal(job.CreatedAt) ||
				got.StartedAt == nil || got.CompletedAt == nil || !got.ExpiresAt.Equal(got.CompletedAt.Add(time.Hour)) {
				t.Errorf("the record lost who owns the job or its times: %+v", got)
			}
		})
	}
}

// What the run left in the metadata stays in a record with room for it.
func TestARecordWithRoomKeepsItsMetadata(t *testing.T) {
	store := limitedStore(t)
	startWorker(t, store, func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		return answerOf(1000), map[string]string{"cost": "0.01"}, nil
	})
	job := queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"})
	job.Metadata = map[string]string{"team": "core"}
	got := waitForEnd(t, store, submit(t, store, job))
	if got.Status != StatusCompleted || got.Metadata["cost"] != "0.01" || got.Metadata["team"] != "core" {
		t.Errorf("%s with metadata %v, want completed with the cost and the team", got.Status, got.Metadata)
	}
}

// A provider's error that is too large to store is made shorter. It stays that error: the
// job had no answer that could be too large.
func TestAnOversizedProviderErrorKeepsItsStatusAndCode(t *testing.T) {
	secret := "sk-" + strings.Repeat("a1B2", 8)
	for name, err := range map[string]*models.APIError{
		"message":      {Message: "quota is used up " + strings.Repeat("é", 4000)},
		"metadata":     {Message: "quota is used up", Metadata: map[string]any{"detail": strings.Repeat("d", 5000)}},
		"retry header": {Message: "quota is used up", RetryAfter: strings.Repeat("9", 5000)},
		// The cut is within the credential, of which no part may stay.
		"credential at the cut": {Message: "quota is used up " + strings.Repeat("x", maxStoredErrorText-30) + " " + secret + strings.Repeat(" y", 3000)},
	} {
		t.Run(name, func(t *testing.T) {
			err.Status, err.Type, err.Code, err.RetryAfterSec = http.StatusTooManyRequests, models.ErrTypeRateLimit, "provider_429", 7
			store := limitedStore(t)
			startWorker(t, store, func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
				return nil, nil, err
			})
			got := waitForEnd(t, store, submit(t, store, queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"})))
			if got.Status != StatusFailed || got.Error == nil {
				t.Fatalf("%s with %+v, want a failed job", got.Status, got.Error)
			}
			if e := got.Error; e.Status != http.StatusTooManyRequests || e.Type != models.ErrTypeRateLimit || e.Code != "provider_429" || e.RetryAfterSec != 7 {
				t.Errorf("error = %d %s %s, retry after %d, want the provider's", e.Status, e.Type, e.Code, e.RetryAfterSec)
			}
			if !strings.HasPrefix(got.Error.Message, "quota is used up") {
				t.Errorf("message = %.60q, want the beginning of the provider's", got.Error.Message)
			}
			if cut := len(err.Message) > testPayloadLimit; cut != strings.HasSuffix(got.Error.Message, "...") {
				t.Errorf("message ends in %q, cut %v", got.Error.Message[max(0, len(got.Error.Message)-5):], cut)
			}
			if strings.Contains(got.Error.Message, secret[:8]) {
				t.Errorf("the message has a part of a credential")
			}
		})
	}
}

// The log says what was saved, which is not always what the provider call gave.
func TestTheLogSaysHowTheJobWasSaved(t *testing.T) {
	const completed, failed = "async job completed", "async job failed"
	t.Run("completed", func(t *testing.T) {
		buf, store := captureDebugLog(t), limitedStore(t)
		startWorker(t, store, func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
			return answerOf(10), nil, nil
		})
		submit(t, store, queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"}))
		if out := waitLogLine(buf, completed); !strings.Contains(out, completed) || strings.Contains(out, failed) {
			t.Errorf("log = %s", out)
		}
	})
	t.Run("answer too large", func(t *testing.T) {
		buf, store := captureDebugLog(t), limitedStore(t)
		startWorker(t, store, func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
			return answerOf(5000), nil, nil
		})
		waitForEnd(t, store, submit(t, store, queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"})))
		if out := waitLogLine(buf, failed); !strings.Contains(out, failed) || !strings.Contains(out, "code=result_too_large status=507") || strings.Contains(out, completed) {
			t.Errorf("log = %s", out)
		}
	})
	t.Run("lease lost", func(t *testing.T) {
		buf, store := captureDebugLog(t), limitedStore(t)
		job := queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"})
		startWorker(t, store, func(ctx context.Context, _ *models.ChatCompletionRequest, _ map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
			return answerOf(10), nil, store.redis.client.Do(func(rdb redis.UniversalClient) error {
				return rdb.Del(ctx, store.redis.leaseKey(job.ID)).Err()
			})
		})
		submit(t, store, job)
		const want = "async job outcome was not saved: its lease was lost"
		if out := waitLogLine(buf, want); !strings.Contains(out, want) || strings.Contains(out, completed) {
			t.Errorf("log = %s", out)
		}
	})
	t.Run("not saved", func(t *testing.T) {
		buf, store := captureDebugLog(t), limitedStore(t)
		var down atomic.Bool
		do := store.redis.exec
		store.redis.exec = func(fn func(redis.UniversalClient) error) error {
			if down.Load() {
				return errors.New("down")
			}
			return do(fn)
		}
		startWorker(t, store, func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
			down.Store(true)
			return answerOf(10), nil, nil
		})
		submit(t, store, queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"}))
		const want = "failed to persist async job completion"
		out := waitLogLine(buf, want)
		time.Sleep(50 * time.Millisecond) // the outcome was logged right after
		if out = buf.String(); !strings.Contains(out, want) || strings.Contains(out, completed) {
			t.Errorf("log = %s", out)
		}
	})
}

// A job whose worker is gone ends, also when its request leaves no room for the error.
func TestAnInterruptedJobNearTheLimitEnds(t *testing.T) {
	store := limitedStore(t)
	job := queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"})
	raw, err := encodeStoredJob(job)
	if err != nil {
		t.Fatal(err)
	}
	job.Request.User = strings.Repeat("u", testPayloadLimit-len(raw)-20)
	submit(t, store, job)
	if _, claimed, err := store.redis.claimLease(job.ID, "gone", minLeaseTTL); err != nil || claimed == nil {
		t.Fatalf("claim: %v, %v", claimed, err)
	}
	time.Sleep(2 * minLeaseTTL)
	if n, err := store.redis.reapExpiredLeases(time.Now()); err != nil || n != 1 {
		t.Fatalf("reaped %d, %v, want the job", n, err)
	}
	if got := waitForEnd(t, store, job.ID); got.Error == nil || got.Error.Code != "job_interrupted" {
		t.Errorf("error = %+v, want job_interrupted", got.Error)
	}
}
