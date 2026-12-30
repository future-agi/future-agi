package batch

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	// readStepBytes is the processor's budget for a group of results.
	// The store transfers larger individual items in pieces.
	readStepBytes = RedisCallBytes
	// resultReadLimit is how long the steps that read all results of a batch take
	// together at most.
	resultReadLimit = time.Minute
	// largeReads is how many steps of reads with more than one a gateway makes at
	// once, and largeReadWait how long the next one waits for a place.
	largeReads    = 4
	largeReadWait = 15 * time.Second
)

// ErrReadsBusy means that every place for a large read stayed taken.
var ErrReadsBusy = errors.New("too many large batches are being read")

// Select a page of whole results. Reserve space for each index and its
// framing. A reference or a large legacy field starts a page of its own.
// In the latter case the length stands in for the value in this reply.
var resultsScript = redis.NewScript(`
local i, total, room, out = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3]), {0}
if redis.call('EXISTS', KEYS[1]) == 0 or (i > 0 and redis.call('EXISTS', KEYS[2]) == 0) then
  return false
end
while i < total do
  local n = redis.call('HSTRLEN', KEYS[2], i)
  if n > 0 then
    if n + 48 > room and #out > 1 then break end
    if n > room and n > 128 then return {i + 1, i, n} end
    local value = redis.call('HGET', KEYS[2], i)
    if string.sub(value, 1, 1) == '~' then
      if #out == 1 then return {i + 1, i, value} end
      break
    end
    room = room - n - 48
    out[#out + 1] = i
    out[#out + 1] = value
  end
  i = i + 1
end
out[1] = i
return out
`)

// Check the reference on every read. An expired batch or a replacement
// during a read ends the read with an error, never a partial result.
// Existing large hash fields have no range command. Slice them in Redis
// and compare their digest across reads, including same-length updates.
var resultPartScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return false end
local index, ref, start, count = ARGV[1], ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4])
local value = redis.call('HGET', KEYS[2], index)
if not value then return false end
if ref == '' then
  if #value ~= tonumber(ARGV[5]) then return false end
  return {redis.sha1hex(value), string.sub(value, start + 1, start + count)}
end
if value ~= ref then return false end
local step = tonumber(ARGV[5])
local off = start - start % step
local part = redis.call('HGET', KEYS[3], ref .. ':' .. off)
if not part then return false end
return {'', string.sub(part, start - off + 1, start - off + count)}
`)

// ReadResults reads a page of complete results and the next item index.
func ReadResults(ctx context.Context, rdb redis.Scripter, recordKey, resultsKey string, from, total int) (map[int][]byte, int, error) {
	return ReadResultsWithLimit(ctx, rdb, recordKey, resultsKey, from, total, RedisBodyBytes)
}

// ReadResultsWithLimit applies the store's payload budget to every reply.
func ReadResultsWithLimit(ctx context.Context, rdb redis.Scripter, recordKey, resultsKey string, from, total, limit int) (map[int][]byte, int, error) {
	if limit <= 0 || limit > RedisBodyBytes {
		return nil, 0, errDecodeResult
	}
	keys := []string{recordKey, resultsKey}
	answer, err := resultsScript.Run(ctx, rdb, keys, from, total, limit).Slice()
	if err != nil {
		return nil, 0, err
	}
	next, _ := answer[0].(int64)
	results := make(map[int][]byte, len(answer)/2)
	for i := 1; i+1 < len(answer); i += 2 {
		index := int(answer[i].(int64))
		value, inline := answer[i+1].(string)
		if inline && !strings.HasPrefix(value, "~") {
			results[index] = []byte(value)
			continue
		}
		length, _ := answer[i+1].(int64)
		result, err := readResultParts(ctx, rdb, append(keys, resultsKey+":parts"), index, value, int(length), limit)
		if err != nil {
			return nil, 0, err
		}
		results[index] = result
	}
	return results, int(next), nil
}

// A legacy field supplies only its length. A reference also identifies the
// writer's piece size, which can differ from this reader's transfer budget.
func readResultParts(ctx context.Context, rdb redis.Scripter, keys []string, index int, ref string, n, limit int) ([]byte, error) {
	step := n
	var digest string
	if ref != "" {
		if _, err := fmt.Sscanf(ref, "~%d:%d:%s", &n, &step, &digest); err != nil || len(digest) != 64 || step <= 0 || step > RedisBodyBytes || n <= step {
			return nil, errDecodeResult
		}
	}
	var version string
	var result []byte
	for off := 0; off < n; {
		count := min(limit, step-off%step, n-off)
		part, err := resultPartScript.Run(ctx, rdb, keys, index, ref, off, count, step).StringSlice()
		if err != nil {
			return nil, err
		}
		if len(part) != 2 || len(part[1]) != count || off > 0 && version != part[0] {
			return nil, errDecodeResult
		}
		version = part[0]
		result = append(result, part[1]...)
		off += count
	}
	if ref != "" && fmt.Sprintf("%x", sha256.Sum256(result)) != digest {
		return nil, errDecodeResult
	}
	return result, nil
}

// resultSteps reads the results of a stored batch step by step.
type resultSteps struct {
	read  func(ctx context.Context, from, total int) (map[int][]byte, int, error) // as ReadResults
	total int
	owner string
	turns *readTurns // nil: no step needs a place
	spent time.Duration
}

// step reads the results from index from on, and where the next step starts.
// From the second one on a step holds a place in turns, for as long as it reads
// and not while its caller sends what it read. The time of all steps together
// has a limit, which leaves out what their caller does in between.
func (s *resultSteps) step(ctx context.Context, from int) (map[int][]byte, int, error) {
	if s.spent > resultReadLimit {
		return nil, 0, fmt.Errorf("the results were not read within %s", resultReadLimit)
	}
	began := time.Now()
	defer func() { s.spent += time.Since(began) }()
	if from > 0 && s.turns != nil {
		leave, err := s.turns.take(ctx, s.owner)
		if err != nil {
			return nil, 0, err
		}
		defer leave()
	}
	// Checked here and not as a deadline of the read, which would count as a
	// failure of Redis.
	if err := ctx.Err(); err != nil {
		return nil, 0, err
	}
	ctx, cancel := context.WithTimeout(ctx, sharedStoreTimeout)
	defer cancel()
	return s.read(ctx, from, s.total)
}

// indexes tells which items of the batch have a result.
func (s *resultSteps) indexes(ctx context.Context) (map[int]bool, error) {
	all := make(map[int]bool)
	for from := 0; from < s.total; {
		part, next, err := s.step(ctx, from)
		if err != nil {
			return nil, err
		}
		for index := range part {
			all[index] = true
		}
		from = next
	}
	return all, nil
}

// readTurns are the places for large reads. One owner gets all but one of them
// at most, so one stays for the others.
type readTurns struct {
	all    chan struct{}
	owners sync.Map // owner -> its own chan struct{}
}

func (r *readTurns) take(ctx context.Context, owner string) (leave func(), err error) {
	ctx, cancel := context.WithTimeoutCause(ctx, largeReadWait, ErrReadsBusy)
	defer cancel()
	own, _ := r.owners.LoadOrStore(owner, make(chan struct{}, largeReads-1))
	mine := own.(chan struct{})
	select {
	case mine <- struct{}{}:
	case <-ctx.Done():
		return nil, context.Cause(ctx)
	}
	select {
	case r.all <- struct{}{}:
		return func() { <-r.all; <-mine }, nil
	case <-ctx.Done():
		<-mine
		return nil, context.Cause(ctx)
	}
}
