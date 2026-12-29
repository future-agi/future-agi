package batch

import (
	"context"
	"crypto/sha256"
	"fmt"
	"strconv"

	"github.com/redis/go-redis/v9"
)

// RedisCallBytes bounds a batch transfer. Leave room for the script on an
// EVALSHA miss, the keys, fixed arguments and Redis protocol framing.
const RedisCallBytes = 1 << 20
const RedisBodyBytes = RedisCallBytes - (8 << 10)

// RedisBodyLimit reserves at least 4 KiB for script text, numbers, fixed
// arguments and framing even with longer key prefixes or caller metadata.
func RedisBodyLimit(keys []string, fields ...string) int {
	room := RedisCallBytes - (4 << 10)
	for _, key := range keys {
		room -= len(key)
	}
	for _, field := range fields {
		room -= len(field)
	}
	return min(RedisBodyBytes, room)
}

// Large results have a small reference in the usual index field. Their
// immutable pieces live in one companion hash per batch, so renewal and
// retention have constant cost. Content addressing makes retries reuse the
// same fields even after a lost reply. Only the commit publishes a reference.
var putPartScript = redis.NewScript(`
local ttl = redis.call('PTTL', KEYS[1])
if ttl <= 0 then return 0 end
local lease = redis.call('GET', KEYS[2])
if lease ~= ARGV[1] and (lease or ARGV[2] == '1') then return 0 end
redis.call('HSET', KEYS[3], ARGV[3], ARGV[4])
redis.call('PEXPIRE', KEYS[3], ttl)
return 1
`)

// StageResult returns the inline value or the reference to commit. The
// shared store also keeps late answers when its owner's lease has expired.
func StageResult(ctx context.Context, rdb redis.Scripter, record, lease, results, owner string, requireLease bool, body []byte, limit int) ([]byte, error) {
	if limit <= 0 || limit > RedisBodyBytes {
		return nil, errEncode
	}
	if len(body) <= limit {
		return body, nil
	}
	ref := fmt.Sprintf("~%d:%d:%x", len(body), limit, sha256.Sum256(body))
	keys := []string{record, lease, results + ":parts"}
	for off := 0; off < len(body); off += limit {
		field := ref + ":" + strconv.Itoa(off)
		ok, err := putPartScript.Run(ctx, rdb, keys, owner, requireLease, field, body[off:min(off+limit, len(body))]).Int64()
		if err != nil {
			return nil, err
		}
		if ok == 0 {
			return nil, ErrLeaseLost
		}
	}
	return []byte(ref), nil
}

// CheckResultLua checks the staged lengths inside the publishing script.
// A missing piece leaves the item available for a retry. Inline JSON never
// starts with the reference prefix.
const CheckResultLua = `
local function complete(parts, value)
  if string.sub(value, 1, 1) ~= '~' then return true end
  local n, step = string.match(value, '^~(%d+):(%d+):')
  n, step = tonumber(n), tonumber(step)
  if not n or not step or step < 1 then return false end
  for off = 0, n - 1, step do
    if redis.call('HSTRLEN', parts, value .. ':' .. off) ~= math.min(step, n - off) then
      return false
    end
  end
  return true
end
`
