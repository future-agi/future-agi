package quota

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"strings"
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

// countTime is how long a place stays after its request has ended, for the log to
// arrive and be counted. A place that nobody frees ends then: its log was lost, or
// this gateway was killed.
const countTime = 2 * time.Minute

// placesRetryAfterSec tells a client when to try again while the last places are
// taken by requests that are not counted yet.
const placesRetryAfterSec = 10

// pauseAtKey holds "<requests>|<version>", or "none|<version>" when the limit has
// just been removed.
func pauseAtKey(orgID string) string { return fmt.Sprintf("pause_at:%s:gateway_requests", orgID) }

// placesKey is a sorted set: request id, and when its place ends (Unix ms).
func placesKey(orgID string) string { return fmt.Sprintf("held:%s:gateway_requests", orgID) }

// takePlaceScript answers 0 when the request may start, 1 when the limit is
// reached by what is counted, 2 when it is reached only with the places taken.
//
// KEYS: limit, places, requests counted this month. ARGV: request id, milliseconds
// until the place ends.
var takePlaceScript = redis.NewScript(`
local limit = tonumber(string.match(redis.call('GET', KEYS[1]) or '', '^(%d+)|'))
if not limit then return 0 end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if not redis.call('ZSCORE', KEYS[2], ARGV[1]) then
  local counted = tonumber(redis.call('GET', KEYS[3])) or 0
  if counted >= limit then return 1 end
  if counted + redis.call('ZCARD', KEYS[2]) >= limit then return 2 end
end
redis.call('ZADD', KEYS[2], now + tonumber(ARGV[2]), ARGV[1])
if redis.call('PTTL', KEYS[2]) < tonumber(ARGV[2]) then
  redis.call('PEXPIRE', KEYS[2], ARGV[2])
end
return 0
`)

// endPlaceScript lets a place that is still taken end in ARGV[2] milliseconds, or
// frees it when that is 0.
var endPlaceScript = redis.NewScript(`
if tonumber(ARGV[2]) == 0 then return redis.call('ZREM', KEYS[1], ARGV[1]) end
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then return 0 end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
return redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[1])
`)

// TakePlaces makes a request count against its organization's limit from its
// start. longestCall is the longest a request may run. Call it before the first
// request, and only where request logs are sent to the platform: without them
// nothing is counted and no place is freed.
func (p *Plugin) TakePlaces(longestCall time.Duration) { p.longestCall = longestCall }

// takesPlace reports whether rc can count against the limit that pauseAt holds.
func (p *Plugin) takesPlace(rc *models.RequestContext, pauseAt string) bool {
	return p.longestCall > 0 && pauseAt != "" && !strings.HasPrefix(pauseAt, "none") &&
		rc.RequestID != "" && !neverCounts(rc)
}

// neverCounts reports whether rc comes with one of the platform's own keys: of its
// services, of a run that it pays for, or the one with which it runs an
// organization's prompts and evaluations on that organization's provider keys. The
// platform counts such work itself, not as gateway requests.
func neverCounts(rc *models.RequestContext) bool {
	return rc.Metadata["key_type"] == "internal" || models.PlatformFunded(rc) ||
		rc.Metadata["key_auth_platform_byok"] == "true"
}

func (p *Plugin) takePlace(callCtx context.Context, rc *models.RequestContext, orgID, usageKey string) pipeline.PluginResult {
	left := p.longestCall
	if deadline, ok := callCtx.Deadline(); ok {
		left = max(0, min(left, time.Until(deadline)))
	}
	ctx, cancel := context.WithTimeout(context.Background(), p.cmdTimeout())
	defer cancel()
	answer, err := takePlaceScript.Run(ctx, p.rdb,
		[]string{pauseAtKey(orgID), placesKey(orgID), usageKey},
		rc.RequestID, (left + countTime).Milliseconds(),
	).Int()
	if err != nil {
		// The pauses were read a moment ago and there is none. The pause still
		// stops this organization once its requests are counted.
		slog.Warn("no place taken for a gateway request; its organization's limit holds once it is counted",
			"error", err, "org_id", orgID)
	}
	switch answer {
	case 1:
		return pipeline.ResultError(limitReached())
	case 2:
		return pipeline.ResultError((&models.APIError{
			Status: http.StatusTooManyRequests,
			Type:   models.ErrTypeRateLimit,
			Code:   "usage_paused",
			Message: "The last gateway requests of your budget are taken by requests that are still running or not counted yet. " +
				"Try again shortly, or raise your budget.",
			RetryAfterSec: placesRetryAfterSec,
		}).MarkLimitRefusal())
	}
	// Also after an error: the script may have run.
	rc.Flags.PlaceTaken = true
	return pipeline.ResultContinue()
}

// endPlace leaves the place of a finished request until its log is counted. It
// never holds up the answer.
func (p *Plugin) endPlace(callCtx context.Context, rc *models.RequestContext) {
	if !rc.Flags.PlaceTaken {
		return
	}
	rc.Flags.PlaceTaken = false
	stays := countTime
	if models.LogRowTaker(callCtx) != nil && len(rc.Errors) > 0 && models.NotDispatched(callCtx) {
		// The caller can send this request again under a new id and drop the log
		// of this try (logging.Plugin.ProcessResponse).
		stays = 0
	}
	key, id := placesKey(rc.Metadata[tenant.MetadataKeyOrgID]), rc.RequestID
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), p.cmdTimeout())
		defer cancel()
		if err := endPlaceScript.Run(ctx, p.rdb, []string{key}, id, stays.Milliseconds()).Err(); err != nil {
			slog.Warn("the place of a finished gateway request stays until its time limit", "error", err, "request_id", id)
		}
	}()
}

func limitReached() *models.APIError {
	return (&models.APIError{
		Status:  http.StatusTooManyRequests,
		Type:    models.ErrTypeRateLimit,
		Code:    "usage_paused",
		Message: "Gateway requests paused — budget limit reached. Adjust your budget or contact support.",
	}).MarkLimitRefusal()
}
