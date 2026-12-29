package redisstate

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"math"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

type LicenseStore struct {
	client *Client
}

func NewLicenseStore(client *Client) *LicenseStore {
	return &LicenseStore{client: client}
}

func (s *LicenseStore) GrantActive(licenseID string, authorizationVersion int) (bool, error) {
	if s == nil || s.client == nil {
		return false, fmt.Errorf("license redis store unavailable")
	}
	var value string
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		result, err := rdb.Get(ctx, "license_grant:"+licenseID).Result()
		if err != nil {
			return err
		}
		value = result
		return nil
	})
	if err != nil {
		return false, err
	}
	return value == "active:"+strconv.Itoa(authorizationVersion), nil
}

func (s *LicenseStore) SessionActive(jti string) (bool, error) {
	if s == nil || s.client == nil {
		return false, fmt.Errorf("license redis store unavailable")
	}
	var value string
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		result, err := rdb.Get(ctx, "license_session:"+jti).Result()
		if err != nil {
			return err
		}
		value = result
		return nil
	})
	if err != nil {
		return false, err
	}
	return value == "active", nil
}

func (s *LicenseStore) InstanceActive(licenseID, instanceID string) (bool, error) {
	if s == nil || s.client == nil {
		return false, fmt.Errorf("license redis store unavailable")
	}
	key := "license_instance:" + licenseID + ":" + instanceID
	var exists bool
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		count, err := rdb.Exists(ctx, key).Result()
		if err != nil {
			return err
		}
		exists = count > 0
		return nil
	})
	if err != nil {
		return false, err
	}
	return exists, nil
}

// AllowRate counts a request against the licence's per-minute window. On a
// refusal, resetSeconds is the time until the next window opens, rounded up so
// a caller that waits that long, as Retry-After tells it to, lands in it.
func (s *LicenseStore) AllowRate(licenseID string, limit int) (allowed bool, resetSeconds int, err error) {
	if limit <= 0 {
		return true, 0, nil
	}
	if s == nil || s.client == nil {
		return false, 0, fmt.Errorf("license redis store unavailable")
	}
	now := time.Now()
	window := now.Unix() / 60
	key := "license_rate:" + licenseID + ":" + strconv.FormatInt(window, 10)
	var count int64
	err = s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		pipe := rdb.TxPipeline()
		incr := pipe.Incr(ctx, key)
		pipe.Expire(ctx, key, 2*time.Minute)
		_, err := pipe.Exec(ctx)
		if err != nil {
			return err
		}
		count = incr.Val()
		return nil
	})
	if err != nil {
		return false, 0, err
	}
	resetSeconds = int(math.Ceil(time.Unix((window+1)*60, 0).Sub(now).Seconds()))
	if resetSeconds < 1 {
		resetSeconds = 1
	}
	return count <= int64(limit), resetSeconds, nil
}

// PeekMonthlyUsage returns whether the current monthly usage is below the
// limit WITHOUT charging. Callers charge only on a successful (2xx) response
// via IncrMonthlyUsage — this prevents failed / non-billable requests from
// consuming the customer's quota.
func (s *LicenseStore) PeekMonthlyUsage(licenseID string, limit int) (bool, error) {
	if limit <= 0 {
		return true, nil
	}
	if s == nil || s.client == nil {
		return false, fmt.Errorf("license redis store unavailable")
	}
	month := time.Now().UTC().Format("2006-01")
	key := "license_usage:" + licenseID + ":" + month
	var count int64
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		result, err := rdb.Get(ctx, key).Result()
		if err == redis.Nil {
			count = 0
			return nil
		}
		if err != nil {
			return err
		}
		count, _ = strconv.ParseInt(result, 10, 64)
		return nil
	})
	if err != nil {
		return false, err
	}
	return count < int64(limit), nil
}

// IncrMonthlyUsage charges one unit against the monthly quota. Called only
// after the upstream request completed with a 2xx status.
func (s *LicenseStore) IncrMonthlyUsage(licenseID string) error {
	if s == nil || s.client == nil {
		return fmt.Errorf("license redis store unavailable")
	}
	month := time.Now().UTC().Format("2006-01")
	key := "license_usage:" + licenseID + ":" + month
	return s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		pipe := rdb.TxPipeline()
		pipe.Incr(ctx, key)
		pipe.Expire(ctx, key, 45*24*time.Hour)
		_, err := pipe.Exec(ctx)
		return err
	})
}

func (s *LicenseStore) GetMonthlyCostUSD(licenseID string) (float64, error) {
	if s == nil || s.client == nil {
		return 0, fmt.Errorf("license redis store unavailable")
	}
	month := time.Now().UTC().Format("2006-01")
	key := "license_cost:" + licenseID + ":" + month
	var cost float64
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		result, err := rdb.Get(ctx, key).Result()
		if err == redis.Nil {
			return nil
		}
		if err != nil {
			return err
		}
		cost, _ = strconv.ParseFloat(result, 64)
		return nil
	})
	return cost, err
}

func (s *LicenseStore) IncrMonthlyCostUSD(licenseID string, costUSD float64) error {
	if s == nil || s.client == nil || costUSD <= 0 {
		return nil
	}
	month := time.Now().UTC().Format("2006-01")
	key := "license_cost:" + licenseID + ":" + month
	return s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		pipe := rdb.TxPipeline()
		pipe.IncrByFloat(ctx, key, costUSD)
		pipe.Expire(ctx, key, 45*24*time.Hour)
		_, err := pipe.Exec(ctx)
		return err
	})
}

// MonthlyUsageReservation represents an in-flight monthly quota hold that must
// be either settled on a 2xx response or released on failure/abandonment.
type MonthlyUsageReservation struct {
	LicenseID string
	Month     string
	Token     string
}

var reserveMonthlyUsageScript = redis.NewScript(`
local usageKey = KEYS[1]
local resvKey = KEYS[2]
local limit = tonumber(ARGV[1])
local nowMs = tonumber(ARGV[2])
local expireMs = tonumber(ARGV[3])
local token = ARGV[4]
local ttlSeconds = tonumber(ARGV[5])

redis.call("ZREMRANGEBYSCORE", resvKey, "-inf", nowMs)
local used = tonumber(redis.call("GET", usageKey) or "0")
local inflight = tonumber(redis.call("ZCARD", resvKey))
if used + inflight >= limit then
	return 0
end
redis.call("ZADD", resvKey, expireMs, token)
redis.call("EXPIRE", resvKey, ttlSeconds)
return 1
`)

// The reservation cannot tell a repeat from a call that outlived it, so the script
// has the marker of a booking (see booking.go).
var settleMonthlyUsageScript = redis.NewScript(`
local usageKey = KEYS[1]
local resvKey = KEYS[2]
local sentKey = KEYS[3]
local token = ARGV[1]
local ttlSeconds = tonumber(ARGV[2])
local sentSeconds = tonumber(ARGV[3])

redis.call("ZREM", resvKey, token)
if redis.call("EXISTS", sentKey) == 1 then
	return 0
end
redis.call("INCR", usageKey)
redis.call("EXPIRE", usageKey, ttlSeconds)
redis.call("SET", sentKey, "1", "EX", sentSeconds)
return 1
`)

func newReservationToken(nowMs int64) string {
	var raw [8]byte
	_, _ = rand.Read(raw[:])
	return fmt.Sprintf("%d-%s", nowMs, hex.EncodeToString(raw[:]))
}

// ReserveMonthlyUsage atomically checks settled usage plus active in-flight
// reservations against limit and, if capacity remains, records a time-bounded
// reservation token so concurrent requests cannot oversubscribe the cap.
func (s *LicenseStore) ReserveMonthlyUsage(licenseID string, limit int, ttl time.Duration) (*MonthlyUsageReservation, bool, error) {
	if limit <= 0 {
		return nil, true, nil
	}
	if s == nil || s.client == nil {
		return nil, false, fmt.Errorf("license redis store unavailable")
	}
	if ttl <= 0 {
		ttl = 5 * time.Minute
	}
	now := time.Now().UTC()
	month := now.Format("2006-01")
	usageKey := "license_usage:" + licenseID + ":" + month
	resvKey := "license_usage_resv:" + licenseID + ":" + month
	nowMs := now.UnixMilli()
	expireMs := now.Add(ttl).UnixMilli()
	token := newReservationToken(nowMs)
	ttlSeconds := int64((45 * 24 * time.Hour).Seconds())

	var admitted int64
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		val, err := reserveMonthlyUsageScript.Run(
			ctx, rdb, []string{usageKey, resvKey},
			limit, nowMs, expireMs, token, ttlSeconds,
		).Int64()
		if err != nil {
			return err
		}
		admitted = val
		return nil
	})
	if err != nil {
		return nil, false, err
	}
	if admitted == 0 {
		return nil, false, nil
	}
	return &MonthlyUsageReservation{
		LicenseID: licenseID,
		Month:     month,
		Token:     token,
	}, true, nil
}

// SettleMonthlyUsage converts an admitted reservation into a settled monthly
// usage charge after a 2xx response. It counts once, also when the client sends it again.
func (s *LicenseStore) SettleMonthlyUsage(resv *MonthlyUsageReservation) error {
	if resv == nil {
		return nil
	}
	if s == nil || s.client == nil {
		return fmt.Errorf("license redis store unavailable")
	}
	usageKey := "license_usage:" + resv.LicenseID + ":" + resv.Month
	resvKey := "license_usage_resv:" + resv.LicenseID + ":" + resv.Month
	sentKey := "license_usage_sent:{" + usageKey + "}:" + resv.Token
	ttlSeconds := int64((45 * 24 * time.Hour).Seconds())
	return s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		return settleMonthlyUsageScript.Run(
			ctx, rdb, []string{usageKey, resvKey, sentKey},
			resv.Token, ttlSeconds, s.client.bookingLife(),
		).Err()
	})
}

// ReleaseMonthlyUsage releases an unused reservation on non-2xx or aborted
// requests so capacity is immediately available to other requests.
func (s *LicenseStore) ReleaseMonthlyUsage(resv *MonthlyUsageReservation) error {
	if resv == nil {
		return nil
	}
	if s == nil || s.client == nil {
		return fmt.Errorf("license redis store unavailable")
	}
	resvKey := "license_usage_resv:" + resv.LicenseID + ":" + resv.Month
	return s.client.Do(func(rdb redis.UniversalClient) error {
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		return rdb.ZRem(ctx, resvKey, resv.Token).Err()
	})
}
