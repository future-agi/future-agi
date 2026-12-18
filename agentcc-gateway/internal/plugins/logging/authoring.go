package logging

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/redis/go-redis/v9"
)

// AuthoringOutbox retains billing evidence until the platform acknowledges it.
// It has no TTL, retry limit, or ordinary request-log buffer limit. Redis must
// use persistence and noeviction for this accounting queue.
type AuthoringOutbox struct {
	redis   redis.UniversalClient
	queue   string
	sender  *LogFlusher
	mu      sync.Mutex
	pending map[string]TraceRecord

	// What the last complete flush saw: records still queued after it, and how
	// many of those the control plane refused (4xx). Both are read by Metrics,
	// so a record that is retried forever is visible, not silent.
	queued   atomic.Int64
	rejected atomic.Int64
}

func NewAuthoringOutbox(rdb redis.UniversalClient, prefix, url, secret string) *AuthoringOutbox {
	return &AuthoringOutbox{redis: rdb, queue: prefix + "authoring:usage:v1", sender: NewLogFlusher(url, secret, time.Second, 100), pending: make(map[string]TraceRecord)}
}

func isAuthoring(rc *models.RequestContext) bool {
	return rc.Metadata["key_type"] == "internal" && strings.HasPrefix(rc.Metadata["auth_key_id"], "harness_authoring_")
}

func (o *AuthoringOutbox) Ready(ctx context.Context) error {
	o.mu.Lock()
	backlog := len(o.pending)
	o.mu.Unlock()
	if backlog > 0 {
		return fmt.Errorf("authoring evidence waiting for persistence")
	}
	return o.redis.Ping(ctx).Err()
}

func (o *AuthoringOutbox) Put(rec TraceRecord) error {
	// Do not inherit the caller's cancellation: an interrupted stream still costs tokens.
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	body, err := json.Marshal(rec)
	if err == nil {
		err = o.redis.HSet(ctx, o.queue, rec.RequestID, body).Err()
	}
	if err != nil {
		// Stop admitting authoring calls until this evidence has been persisted.
		o.mu.Lock()
		o.pending[rec.RequestID] = rec
		o.mu.Unlock()
		slog.Error("authoring usage persistence failed", "request_id", rec.RequestID)
	}
	return err
}

func (o *AuthoringOutbox) Run(ctx context.Context) {
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	for {
		o.Flush(ctx)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (o *AuthoringOutbox) Flush(ctx context.Context) {
	o.mu.Lock()
	pending := make([]TraceRecord, 0, len(o.pending))
	for _, rec := range o.pending {
		pending = append(pending, rec)
	}
	o.mu.Unlock()
	for _, rec := range pending {
		if o.Put(rec) == nil {
			o.mu.Lock()
			delete(o.pending, rec.RequestID)
			o.mu.Unlock()
		}
	}
	var cursor uint64
	var queued, rejected int64
	for {
		entries, next, err := o.redis.HScan(ctx, o.queue, cursor, "*", 100).Result()
		if err != nil {
			return
		}
		for i := 0; i+1 < len(entries); i += 2 {
			var rec TraceRecord
			if json.Unmarshal([]byte(entries[i+1]), &rec) != nil {
				slog.Error("authoring usage queue contains invalid evidence", "request_id", entries[i])
				queued++
				rejected++
				continue
			}
			body, err := encodeLogs([]TraceRecord{rec})
			if err != nil {
				queued++
				continue
			}
			status, _, err := o.sender.post(ctx, body)
			if err != nil || status >= 500 || status == http.StatusTooManyRequests {
				return
			}
			if status < 200 || status >= 300 {
				// Keep a rejected record for reconciliation without holding back
				// unrelated requests in this batch.
				slog.Error("authoring usage delivery rejected", "request_id", rec.RequestID, "status", status)
				queued++
				rejected++
				continue
			}
			// Multiple replicas may deliver the same record; the platform deduplicates
			// by authenticated key and server-generated request ID before emitting usage.
			if o.redis.HDel(ctx, o.queue, entries[i]).Err() != nil {
				return
			}
		}
		if next == 0 {
			o.queued.Store(queued)
			o.rejected.Store(rejected)
			return
		}
		cursor = next
	}
}

// Metrics is the metrics registry's collector for the outbox:
// agentcc_authoring_outbox_queued, the records the last complete flush left
// queued; agentcc_authoring_outbox_rejected, how many of those the control
// plane refused (they are kept and re-sent, so a non-zero value needs an
// operator); and agentcc_authoring_outbox_unpersisted, records Redis has not
// taken yet (authoring calls are refused while it is above zero).
func (o *AuthoringOutbox) Metrics() []metrics.Family {
	o.mu.Lock()
	unpersisted := len(o.pending)
	o.mu.Unlock()
	return []metrics.Family{
		{
			Name:    "agentcc_authoring_outbox_queued",
			Help:    "Authoring usage records still queued for the control plane after the last complete flush",
			Type:    "gauge",
			Samples: []metrics.Sample{{Value: float64(o.queued.Load())}},
		},
		{
			Name:    "agentcc_authoring_outbox_rejected",
			Help:    "Queued authoring usage records the control plane refused (4xx) on the last complete flush; kept and re-sent",
			Type:    "gauge",
			Samples: []metrics.Sample{{Value: float64(o.rejected.Load())}},
		},
		{
			Name:    "agentcc_authoring_outbox_unpersisted",
			Help:    "Authoring usage records not yet persisted to Redis; authoring calls are refused while above zero",
			Type:    "gauge",
			Samples: []metrics.Sample{{Value: float64(unpersisted)}},
		},
	}
}
