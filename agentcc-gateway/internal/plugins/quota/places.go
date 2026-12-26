package quota

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

// An organization can set a limit at which its gateway requests pause. The
// platform counts a request from its log, some seconds after its answer, and
// sets the pause then. On that count alone, every request that starts in between
// is let in, however many they are.
//
// So a request takes a place when it starts. The limit is reached by the requests
// counted and the places taken together. The platform frees the place in the step
// in which it counts the request, or when it reads that the request does not count.
//
// The platform publishes the limit (pauseAtKey) and frees the places (placesKey).
// An organization without a limit has no such key, and its requests take none.
//
// A request takes its place in the read of the pauses that every request does. All
// other work on places is one step in the background for the whole gateway, so that
// they cost no request a round trip or a connection more.

const (
	// placeLife is how long a place stays when nobody renews it: its request has
	// ended and its log is on the way or lost, or this gateway was killed.
	placeLife = 2 * time.Minute
	// placesRenewed is how often the places of running requests are renewed.
	placesRenewed = 30 * time.Second
	// placesRest is how long no place is taken after a Redis refused to keep one.
	placesRest = time.Minute
	// placesPerScript bounds how long one script holds up the Redis.
	placesPerScript = 500
	// placesRetryAfterSec tells a client when to try again while the last places
	// are taken by requests that are not counted yet.
	placesRetryAfterSec = 10
)

// pauseAtKey holds "<requests>|<version>", or "none|<version>" when the limit has
// just been removed.
func pauseAtKey(orgID string) string { return fmt.Sprintf("pause_at:%s:gateway_requests", orgID) }

// placesKey is a sorted set: request id, and when its place ends (Unix ms).
func placesKey(orgID string) string { return fmt.Sprintf("held:%s:gateway_requests", orgID) }

const (
	placeTaken       = 1
	limitUsedUp      = -1 // by what is counted
	limitPlacesTaken = -2 // only with the places taken
)

// takePlaceScript answers one of the above, or 0 for a request that needs no place:
// its organization has no limit, or is paused and refused anyway.
//
// KEYS: limit, places, requests counted this month, the two pauses. ARGV: request
// id, life of the place in ms.
var takePlaceScript = redis.NewScript(`
local limit = tonumber(string.match(redis.call('GET', KEYS[1]) or '', '^(%d+)|'))
if not limit or redis.call('EXISTS', KEYS[4], KEYS[5]) > 0 then return 0 end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if not redis.call('ZSCORE', KEYS[2], ARGV[1]) then
  local counted = tonumber(redis.call('GET', KEYS[3])) or 0
  if counted >= limit then return -1 end
  if counted + redis.call('ZCARD', KEYS[2]) >= limit then return -2 end
end
redis.call('ZADD', KEYS[2], now + tonumber(ARGV[2]), ARGV[1])
redis.call('PEXPIRE', KEYS[2], ARGV[2])
return 1
`)

// renewPlacesScript renews those of the places that are still taken: one that the
// platform has freed does not come back. KEYS: places. ARGV: life in ms, request ids.
var renewPlacesScript = redis.NewScript(`
local t = redis.call('TIME')
local ends = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000) + tonumber(ARGV[1])
for i = 2, #ARGV do redis.call('ZADD', KEYS[1], 'XX', ends, ARGV[i]) end
return redis.call('PEXPIRE', KEYS[1], ARGV[1])
`)

type place struct{ orgID, requestID string }

// places are those of this gateway's running requests.
type places struct {
	rdb RedisClient
	// longestCall is the longest a request may run. A place is not renewed after it.
	longestCall time.Duration
	timeout     time.Duration
	restUntil   atomic.Int64 // Unix ns
	loading     atomic.Bool

	mu sync.Mutex
	// renewUntil is the zero time for a request that has ended: its place is renewed
	// once more, so that its log has placeLife to arrive.
	renewUntil map[place]time.Time
	freed      map[string][]string
}

// TakePlaces makes a request count against its organization's limit from its
// start, until ctx ends. longestCall is the longest a request may run. Call it
// before the first request, and only where request logs are sent to the platform:
// without them nothing is counted and no place is freed.
func (p *Plugin) TakePlaces(ctx context.Context, longestCall time.Duration) {
	p.places = &places{
		rdb: p.rdb, longestCall: longestCall, timeout: p.cmdTimeout(),
		renewUntil: map[place]time.Time{}, freed: map[string][]string{},
	}
	p.places.load()
	go p.places.keep(ctx)
}

// ask adds the taking of a place to the read of a request, nil when rc takes none.
func (p *places) ask(ctx context.Context, pipe redis.Pipeliner, rc *models.RequestContext, orgID, usageKey string, pauseKeys ...string) *redis.Cmd {
	if p == nil || rc.RequestID == "" || neverCounts(rc) || time.Now().UnixNano() < p.restUntil.Load() {
		return nil
	}
	keys := append([]string{pauseAtKey(orgID), placesKey(orgID), usageKey}, pauseKeys...)
	return pipe.EvalSha(ctx, takePlaceScript.Hash(), keys, rc.RequestID, placeLife.Milliseconds())
}

// neverCounts reports whether rc comes with one of the platform's own keys: of its
// services, of a run that it pays for, or the one with which it runs an
// organization's prompts and evaluations on that organization's provider keys. The
// platform counts such work itself, not as gateway requests.
func neverCounts(rc *models.RequestContext) bool {
	return rc.Metadata["key_type"] == "internal" || models.PlatformFunded(rc) ||
		rc.Metadata["key_auth_platform_byok"] == "true"
}

// taken reads the answer to ask. The pauses were read with it and there is none, so
// a request that got no place is let in: the pause still stops its organization once
// its requests are counted.
func (p *places) taken(asked *redis.Cmd, rc *models.RequestContext, orgID string) pipeline.PluginResult {
	if asked == nil {
		return pipeline.ResultContinue()
	}
	answer, err := asked.Int()
	switch {
	case redis.HasErrorPrefix(err, "NOSCRIPT"): // the Redis was started anew
		if p.loading.CompareAndSwap(false, true) {
			go func() {
				defer p.loading.Store(false)
				p.load()
			}()
		}
	case err != nil:
		p.restWhenRefused(err)
	}
	switch answer {
	case placeTaken:
		rc.Flags.PlaceTaken = true
		p.mu.Lock()
		p.renewUntil[place{orgID, rc.RequestID}] = time.Now().Add(p.longestCall)
		p.mu.Unlock()
	case limitUsedUp:
		return pipeline.ResultError(limitReached())
	case limitPlacesTaken:
		return pipeline.ResultError((&models.APIError{
			Status: http.StatusTooManyRequests,
			Type:   models.ErrTypeRateLimit,
			Code:   "usage_paused",
			Message: "The last gateway requests of your budget are taken by requests that are still running or not counted yet. " +
				"Try again shortly, or raise your budget.",
			RetryAfterSec: placesRetryAfterSec,
		}).MarkLimitRefusal())
	}
	return pipeline.ResultContinue()
}

// end leaves the place of a finished request until its log is counted, or frees it.
func (p *places) end(callCtx context.Context, rc *models.RequestContext) {
	if p == nil || !rc.Flags.PlaceTaken {
		return
	}
	if models.LogRowTaker(callCtx) != nil && len(rc.Errors) > 0 && models.NotDispatched(callCtx) {
		// The caller can send this request again under a new id and drop the log
		// of this try (logging.Plugin.ProcessResponse).
		p.giveBack(rc)
		return
	}
	rc.Flags.PlaceTaken = false
	p.mu.Lock()
	defer p.mu.Unlock()
	p.renewUntil[place{rc.Metadata[tenant.MetadataKeyOrgID], rc.RequestID}] = time.Time{}
}

// giveBack frees the place of a request that will not count.
func (p *places) giveBack(rc *models.RequestContext) {
	if p == nil || !rc.Flags.PlaceTaken {
		return
	}
	rc.Flags.PlaceTaken = false
	pl := place{rc.Metadata[tenant.MetadataKeyOrgID], rc.RequestID}
	p.mu.Lock()
	defer p.mu.Unlock()
	delete(p.renewUntil, pl)
	p.freed[pl.orgID] = append(p.freed[pl.orgID], pl.requestID)
}

// keep renews and frees places until ctx ends.
func (p *places) keep(ctx context.Context) {
	tick := time.NewTicker(time.Second)
	defer tick.Stop()
	for renewed := time.Now(); ; {
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
		p.sendFreed()
		if time.Since(renewed) >= placesRenewed {
			renewed = time.Now()
			p.renew()
		}
	}
}

func (p *places) renew() {
	now := time.Now()
	running := map[string][]string{}
	p.mu.Lock()
	for pl, until := range p.renewUntil {
		if until.IsZero() || until.After(now) {
			running[pl.orgID] = append(running[pl.orgID], pl.requestID)
		}
		if !until.After(now) {
			delete(p.renewUntil, pl)
		}
	}
	p.mu.Unlock()
	p.send(running, func(ctx context.Context, pipe redis.Pipeliner, key string, ids []any) {
		pipe.EvalSha(ctx, renewPlacesScript.Hash(), []string{key}, append([]any{placeLife.Milliseconds()}, ids...)...)
	})
}

func (p *places) sendFreed() {
	p.mu.Lock()
	freed := p.freed
	p.freed = map[string][]string{}
	p.mu.Unlock()
	p.send(freed, func(ctx context.Context, pipe redis.Pipeliner, key string, ids []any) { pipe.ZRem(ctx, key, ids...) })
}

// send runs one step for the places of each organization, all in one round trip. A
// step that fails is not repeated: the places end by themselves.
func (p *places) send(byOrg map[string][]string, step func(context.Context, redis.Pipeliner, string, []any)) {
	if len(byOrg) == 0 {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), p.timeout)
	defer cancel()
	pipe := p.rdb.Pipeline()
	for orgID, ids := range byOrg {
		for some := range slices.Chunk(ids, placesPerScript) {
			args := make([]any, len(some))
			for i, id := range some {
				args[i] = id
			}
			step(ctx, pipe, placesKey(orgID), args)
		}
	}
	_, err := pipe.Exec(ctx)
	if redis.HasErrorPrefix(err, "NOSCRIPT") {
		p.load()
	} else if err != nil {
		slog.Warn("places of gateway requests are not renewed or freed; they end by themselves", "error", err)
	}
}

func (p *places) load() {
	ctx, cancel := context.WithTimeout(context.Background(), p.timeout)
	defer cancel()
	for _, script := range []*redis.Script{takePlaceScript, renewPlacesScript} {
		if err := script.Load(ctx, p.rdb).Err(); err != nil {
			p.restWhenRefused(err)
			return
		}
	}
}

// restWhenRefused takes no places for a while when the Redis refused to keep one: it
// may only be read, or is a cluster. One line says so, not one for each request.
func (p *places) restWhenRefused(err error) {
	var refused redis.Error
	if !errors.As(err, &refused) {
		return // it did not answer; the next request asks again
	}
	now := time.Now()
	if until := p.restUntil.Load(); now.UnixNano() >= until && p.restUntil.CompareAndSwap(until, now.Add(placesRest).UnixNano()) {
		slog.Warn("no places are kept for gateway requests for a while; a limit holds once they are counted",
			"error", err, "for", placesRest.String())
	}
}

func limitReached() *models.APIError {
	return (&models.APIError{
		Status:  http.StatusTooManyRequests,
		Type:    models.ErrTypeRateLimit,
		Code:    "usage_paused",
		Message: "Gateway requests paused — budget limit reached. Adjust your budget or contact support.",
	}).MarkLimitRefusal()
}
