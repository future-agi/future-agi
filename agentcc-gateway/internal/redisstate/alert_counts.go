package redisstate

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

// AlertCounts adds up, for the alert rules that a window without a request
// meets, what every gateway on this Redis counted, and lets one gateway report
// a rule that has come true. Such a rule cannot be judged by one gateway: it can
// be idle while the others work.
//
// A rule has two keys, which share its org's hash tag. The hash holds, on
// Redis's clock in milliseconds:
//
//	v<step>, n<step>  the total and the number of requests that ended in a step
//	since             from when on every request is counted
//	seen, g<gateway>  the last report of all, and of each gateway that runs
//	busy              until when requests in progress hold the rule back
//	wait              until when gateways may still hold counts from an outage
//
// The other key is when the rule last fired. It has the rule's name only, so
// a rule that counts something else from now on keeps its cooldown.
type AlertCounts struct {
	client   *Client
	prefix   string
	gateway  string
	interval time.Duration
}

// NewAlertCounts returns the counts over client for a gateway that reports every
// interval.
func NewAlertCounts(client *Client, prefix string, interval time.Duration) *AlertCounts {
	return &AlertCounts{client: client, prefix: prefix, gateway: rand.Text(), interval: interval}
}

// Interval is how often a gateway reports.
func (c *AlertCounts) Interval() time.Duration { return c.interval }

// lag is how old a count can be before every gateway has reported it. A window is
// judged only when it ended that long ago.
func (c *AlertCounts) lag() time.Duration { return 2 * c.interval }

// hold is how long a gateway that stopped reporting holds a rule back, because it
// can still have counts: longer than the pause of an open circuit breaker. After
// that it is taken for gone.
func (c *AlertCounts) hold() time.Duration { return 6 * c.interval }

// Keep is how long a count that could not be reported is of use.
func (c *AlertCounts) Keep(window time.Duration) time.Duration { return window + c.lag() }

// AlertStep is how finely the requests of a window are told apart.
func AlertStep(window time.Duration) time.Duration {
	return max(window/60, 100*time.Millisecond)
}

// AlertCount is what a gateway counted at one time.
type AlertCount struct {
	Age      time.Duration
	Value    float64
	Requests int64 // that ended, whether the rule counts them or not
}

// AlertReport is what a gateway knows of one rule.
type AlertReport struct {
	// Org is empty for the operator's rules.
	Org string
	// Rule names the rule in its org, and Counted what it counts: rules with
	// the same Counted add up.
	Rule, Counted    string
	Condition        string // <, <= or ==
	Threshold        float64
	Window, Cooldown time.Duration
	// Counting is how long this gateway has been counting for the rule.
	Counting time.Duration
	// Active says that a request was in progress since the last report.
	Active bool
	New    []AlertCount
	// Attempt changes after each report that was answered, and a gateway uses
	// none twice for a Rule. An alert whose answer was lost is given again to
	// the same attempt, whatever the cooldown.
	Attempt int64
	// Check asks whether the rule is due. A gateway that is stopping only
	// reports, and the last time with Leaving.
	Check, Leaving bool
}

// KEYS: counts, last firing.
// ARGV: gateway, attempt, window, step, lag, hold, counting, active, leaving, check,
// condition, threshold, cooldown (times in ms), then age, value and requests of
// each new count.
//
// It answers the value of a rule that is due and records it as fired, else ”.
var alertReportScript = redis.NewScript(`
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local counts, fired, me = KEYS[1], KEYS[2], 'g' .. ARGV[1]
local window, step, lag, hold = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6])
local began = now - tonumber(ARGV[7])

local h = {}
local raw = redis.call('HGETALL', counts)
for i = 1, #raw, 2 do h[raw[i]] = raw[i + 1] end

-- A time in which nobody counted is in no window.
local since, seen, wait = tonumber(h.since), tonumber(h.seen) or 0, tonumber(h.wait) or 0
if not since then
  since = now
elseif began > seen + lag then
  since = math.max(since, began)
end
if now - seen > lag then wait = now + hold end
redis.call('HSET', counts, 'since', string.format('%.0f', since), 'seen', string.format('%.0f', now),
  'wait', string.format('%.0f', wait))
if ARGV[9] == '1' then
  redis.call('HDEL', counts, me)
else
  redis.call('HSET', counts, me, string.format('%.0f', now))
end
local busy = tonumber(h.busy) or 0
if ARGV[8] == '1' then
  busy = now + lag + lag / 2
  redis.call('HSET', counts, 'busy', string.format('%.0f', busy))
end

local before = math.floor((now - lag - window) / step)
for i = 14, #ARGV, 3 do
  local at = math.floor((now - tonumber(ARGV[i])) / step)
  if at > before then
    local id = string.format('%.0f', at)
    h['v' .. id] = redis.call('HINCRBYFLOAT', counts, 'v' .. id, ARGV[i + 1])
    h['n' .. id] = redis.call('HINCRBY', counts, 'n' .. id, ARGV[i + 2])
  end
end
redis.call('PEXPIRE', counts, 2 * (window + hold))

-- value is of the last window that all gateways have reported, latest of the one
-- that ends now, as far as it is known.
local value, ended, latest, missing = 0, 0, 0, false
local settled, recent = math.floor((now - lag) / step), math.floor((now - window) / step)
for field, v in pairs(h) do
  local kind, at = string.match(field, '^([vn])(%d+)$')
  if kind then
    at = tonumber(at)
    if at <= before then
      redis.call('HDEL', counts, field)
    elseif kind == 'n' then
      if at <= settled then ended = ended + tonumber(v) end
    else
      if at <= settled then value = value + tonumber(v) end
      if at > recent then latest = latest + tonumber(v) end
    end
  elseif string.sub(field, 1, 1) == 'g' and field ~= me then
    local silent = now - tonumber(v)
    if silent > hold then
      redis.call('HDEL', counts, field)
    elseif silent > lag then
      missing = true
    end
  end
end

local condition, threshold, cooldown = ARGV[11], tonumber(ARGV[12]), tonumber(ARGV[13])
local function met(x)
  if condition == '<' then return x < threshold end
  if condition == '<=' then return x <= threshold end
  return condition == '==' and x == threshold
end
if ARGV[10] ~= '1' or missing or now < wait or since > now - lag - window
  or (now < busy and ended == 0) or not met(value) or not met(latest) then
  return ''
end
local by = ARGV[1] .. ':' .. ARGV[2]
local last = redis.call('GET', fired)
if last then
  local at, who = string.match(last, '^(%d+) (.*)$')
  if who ~= by and at and now - tonumber(at) < cooldown then return '' end
end
if not last or string.sub(last, -#by) ~= by then
  redis.call('SET', fired, string.format('%.0f', now) .. ' ' .. by, 'PX', math.max(cooldown, 86400000))
end
return string.format('%.17g', value)
`)

// alertReleaseScript takes back a firing that is still the one of ARGV[1].
var alertReleaseScript = redis.NewScript(`
local last = redis.call('GET', KEYS[1])
if last and string.match(last, '^%d+ (.*)$') == ARGV[1] then redis.call('DEL', KEYS[1]) end
return 1
`)

func (c *AlertCounts) keys(r AlertReport) []string {
	owner := "op:{operator}:"
	if r.Org != "" {
		owner = "org:{" + r.Org + "}:"
	}
	id := func(s string) string {
		sum := sha256.Sum256([]byte(s))
		return hex.EncodeToString(sum[:16])
	}
	return []string{c.prefix + owner + "counts:" + id(r.Rule+"\x00"+r.Counted), c.prefix + owner + "fired:" + id(r.Rule)}
}

// Report adds what this gateway counted since its last report. due is true for the
// one gateway that is to send the rule's alert now, with value in it.
func (c *AlertCounts) Report(ctx context.Context, r AlertReport) (value float64, due bool, err error) {
	flag := func(b bool) int {
		if b {
			return 1
		}
		return 0
	}
	ms := time.Duration.Milliseconds
	args := make([]any, 0, 13+3*len(r.New))
	args = append(args, c.gateway, r.Attempt, ms(r.Window), ms(AlertStep(r.Window)), ms(c.lag()), ms(c.hold()), ms(r.Counting),
		flag(r.Active), flag(r.Leaving), flag(r.Check), r.Condition, r.Threshold, ms(r.Cooldown))
	for _, n := range r.New {
		args = append(args, ms(n.Age), n.Value, n.Requests)
	}
	var reply string
	err = c.client.Do(func(rdb redis.UniversalClient) error {
		var err error
		reply, err = alertReportScript.Run(ctx, rdb, c.keys(r), args...).Text()
		return err
	})
	if err != nil || reply == "" {
		return 0, false, err
	}
	if value, err = strconv.ParseFloat(reply, 64); err != nil {
		return 0, false, fmt.Errorf("alert counts: %w", err)
	}
	return value, true, nil
}

// Release takes back the firing that Report just gave for r, so that the rule is
// due again: its alert could not be sent.
func (c *AlertCounts) Release(ctx context.Context, r AlertReport) error {
	return c.client.Do(func(rdb redis.UniversalClient) error {
		return alertReleaseScript.Run(ctx, rdb, c.keys(r)[1:], fmt.Sprintf("%s:%d", c.gateway, r.Attempt)).Err()
	})
}
