package batch

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	// readStepBytes is about how much of a batch's results one Redis call
	// reads, so Redis answers others in between. A larger result is read alone.
	readStepBytes = 1 << 20
	// resultReadLimit ends a read of all results of a batch.
	resultReadLimit = time.Minute
	// largeReads is how many reads of more than one step a gateway makes at
	// once, and largeReadWait how long the next one waits for a place.
	largeReads    = 4
	largeReadWait = 15 * time.Second
)

// ErrReadsBusy means that every place for a large read stayed taken.
var ErrReadsBusy = errors.New("too many large batches are being read")

// resultsScript reads results from index ARGV[1] up to ARGV[2], about ARGV[3]
// bytes of them (KEYS: record, results). It answers the index to go on from,
// then index and result pairs, or nil once the batch is gone: a read that
// began never ends as a shorter list.
var resultsScript = redis.NewScript(`
local i, total, size, out = tonumber(ARGV[1]), tonumber(ARGV[2]), 0, {0}
if redis.call('EXISTS', KEYS[1]) == 0 or (i > 0 and redis.call('EXISTS', KEYS[2]) == 0) then
  return false
end
while i < total do
  local n = redis.call('HSTRLEN', KEYS[2], i)
  if n > 0 then
    if size > 0 and size + n > tonumber(ARGV[3]) then
      break
    end
    size = size + n
    out[#out + 1] = i
    out[#out + 1] = redis.call('HGET', KEYS[2], i)
  end
  i = i + 1
end
out[1] = i
return out
`)

// ReadResults reads the next step of a batch's results, from index from on,
// and the index the next step starts at: total when there is none.
func ReadResults(ctx context.Context, rdb redis.Scripter, recordKey, resultsKey string, from, total int) (map[int][]byte, int, error) {
	answer, err := resultsScript.Run(ctx, rdb, []string{recordKey, resultsKey}, from, total, readStepBytes).Slice()
	if err != nil {
		return nil, 0, err
	}
	next, _ := answer[0].(int64)
	results := make(map[int][]byte, len(answer)/2)
	for i := 1; i+1 < len(answer); i += 2 {
		index, _ := answer[i].(int64)
		result, _ := answer[i+1].(string)
		results[int(index)] = []byte(result)
	}
	return results, int(next), nil
}

// readResults reads all results of owner's batch step by step until ctx ends.
// From the second step on it holds a place in turns; nil turns read without.
func readResults[R any](ctx context.Context, turns *readTurns, owner string, total int, step func(ctx context.Context, from, total int) (map[int]R, int, error)) (map[int]R, error) {
	all, began := make(map[int]R), time.Now()
	for from := 0; from < total; {
		if from > 0 && turns != nil {
			leave, err := turns.take(ctx, owner)
			if err != nil {
				return nil, err
			}
			defer leave()
			turns = nil
		}
		// Checked here and not as a deadline of a step, which would count as a
		// failure of Redis.
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if time.Since(began) > resultReadLimit {
			return nil, fmt.Errorf("the results were not read within %s", resultReadLimit)
		}
		stepCtx, cancel := context.WithTimeout(ctx, sharedStoreTimeout)
		part, next, err := step(stepCtx, from, total)
		cancel()
		if err != nil {
			return nil, err
		}
		maps.Copy(all, part)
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
