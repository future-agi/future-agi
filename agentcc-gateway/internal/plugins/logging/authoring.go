package logging

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"time"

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
	for {
		entries, next, err := o.redis.HScan(ctx, o.queue, cursor, "*", 100).Result()
		if err != nil {
			return
		}
		for i := 0; i+1 < len(entries); i += 2 {
			var rec TraceRecord
			if json.Unmarshal([]byte(entries[i+1]), &rec) != nil {
				slog.Error("authoring usage queue contains invalid evidence", "request_id", entries[i])
				continue
			}
			body, err := encodeLogs([]TraceRecord{rec})
			if err != nil {
				continue
			}
			status, err := o.sender.post(ctx, body)
			if err != nil || status >= 500 || status == http.StatusTooManyRequests {
				return
			}
			if status < 200 || status >= 300 {
				// Keep a rejected record for reconciliation without holding back
				// unrelated requests in this batch.
				slog.Error("authoring usage delivery rejected", "request_id", rec.RequestID, "status", status)
				continue
			}
			// Multiple replicas may deliver the same record; the platform deduplicates
			// by authenticated key and server-generated request ID before emitting usage.
			if o.redis.HDel(ctx, o.queue, entries[i]).Err() != nil {
				return
			}
		}
		if next == 0 {
			return
		}
		cursor = next
	}
}
