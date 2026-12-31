package accountpool

import (
	"context"
	"errors"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
)

// SharedState holds locks and small values with a lifetime that every replica
// of the gateway sees. A store without it is used by one process only.
type SharedState interface {
	// AcquireLock takes the lock name for owner, or renews it when owner has it.
	AcquireLock(ctx context.Context, name, owner string, ttl time.Duration) (bool, error)
	// ReleaseLock gives up the lock name when owner still has it.
	ReleaseLock(ctx context.Context, name, owner string)
	SetShared(ctx context.Context, name, value string, ttl time.Duration) error
	GetShared(ctx context.Context, name string) (value string, found bool, err error)
	DeleteShared(ctx context.Context, name string) error
}

// RestBroadcaster tells the other replicas that an account's rest is over: each
// of them keeps rests for itself.
type RestBroadcaster interface {
	PublishRestCleared(accountID string)
	SetOnRestCleared(fn func(accountID string))
}

var (
	_ SharedState     = (*RedisStore)(nil)
	_ SharedState     = (*FileStore)(nil)
	_ RestBroadcaster = (*RedisStore)(nil)
)

// acquireLockScript is SET NX PX that also renews the lock of the same owner.
// The client can send a command again after a lost answer, which must not make
// an owner lose to itself.
var acquireLockScript = redis.NewScript(`
local held = redis.call('GET', KEYS[1])
if held and held ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
return 1
`)

var releaseLockScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
`)

// AcquireLock implements SharedState.
func (s *RedisStore) AcquireLock(ctx context.Context, name, owner string, ttl time.Duration) (bool, error) {
	if name == "" || owner == "" || ttl <= 0 {
		return false, ErrInvalidInput
	}
	got, err := acquireLockScript.Run(ctx, s.rdb, []string{s.prefix + name}, owner, ttl.Milliseconds()).Int()
	return got == 1, err
}

// ReleaseLock implements SharedState.
func (s *RedisStore) ReleaseLock(ctx context.Context, name, owner string) {
	_ = releaseLockScript.Run(ctx, s.rdb, []string{s.prefix + name}, owner).Err()
}

// SetShared implements SharedState.
func (s *RedisStore) SetShared(ctx context.Context, name, value string, ttl time.Duration) error {
	return s.rdb.Set(ctx, s.prefix+name, value, ttl).Err()
}

// GetShared implements SharedState.
func (s *RedisStore) GetShared(ctx context.Context, name string) (string, bool, error) {
	value, err := s.rdb.Get(ctx, s.prefix+name).Result()
	if errors.Is(err, redis.Nil) {
		return "", false, nil
	}
	return value, err == nil, err
}

// DeleteShared implements SharedState.
func (s *RedisStore) DeleteShared(ctx context.Context, name string) error {
	return s.rdb.Del(ctx, s.prefix+name).Err()
}

// restClearedMessage starts a message about an account on the channel that
// otherwise carries workspace IDs. A gateway that does not know it looks for a
// workspace of that name and finds none.
const restClearedMessage = "!rest-cleared:"

// SetOnRestCleared implements RestBroadcaster.
func (s *RedisStore) SetOnRestCleared(fn func(accountID string)) { s.onRestCleared.Store(&fn) }

// PublishRestCleared implements RestBroadcaster.
func (s *RedisStore) PublishRestCleared(accountID string) {
	if accountID == "" || !s.pubSubEnabled {
		return
	}
	ctx, cancel := s.ctx()
	defer cancel()
	_ = s.rdb.Publish(ctx, s.invalidationChannel(), restClearedMessage+accountID).Err()
}

// receiveChange handles one message of the invalidation channel.
func (s *RedisStore) receiveChange(payload string) {
	payload = strings.TrimSpace(payload)
	if id, ok := strings.CutPrefix(payload, restClearedMessage); ok {
		if fn := s.onRestCleared.Load(); fn != nil {
			(*fn)(id)
		}
		return
	}
	s.invalidateWorkspace(payload)
}

// sharedEntry is one SharedState value or lock of a FileStore.
type sharedEntry struct {
	Value     string    `json:"value"`
	ExpiresAt time.Time `json:"expires_at"`
}

// AcquireLock implements SharedState within this process.
func (s *FileStore) AcquireLock(_ context.Context, name, owner string, ttl time.Duration) (bool, error) {
	if name == "" || owner == "" || ttl <= 0 {
		return false, ErrInvalidInput
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	if held, ok := s.locks[name]; ok && now.Before(held.ExpiresAt) && held.Value != owner {
		return false, nil
	}
	s.locks[name] = sharedEntry{Value: owner, ExpiresAt: now.Add(ttl)}
	return true, nil
}

// ReleaseLock implements SharedState.
func (s *FileStore) ReleaseLock(_ context.Context, name, owner string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.locks[name].Value == owner {
		delete(s.locks, name)
	}
}

// SetShared implements SharedState and writes the value to disk.
func (s *FileStore) SetShared(_ context.Context, name, value string, ttl time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	for key, entry := range s.shared {
		if !now.Before(entry.ExpiresAt) {
			delete(s.shared, key)
		}
	}
	previous, existed := s.shared[name]
	s.shared[name] = sharedEntry{Value: value, ExpiresAt: now.Add(ttl)}
	if err := s.persistLocked(); err != nil {
		if existed {
			s.shared[name] = previous
		} else {
			delete(s.shared, name)
		}
		return err
	}
	return nil
}

// GetShared implements SharedState.
func (s *FileStore) GetShared(_ context.Context, name string) (string, bool, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	entry, ok := s.shared[name]
	if !ok || !time.Now().Before(entry.ExpiresAt) {
		return "", false, nil
	}
	return entry.Value, true, nil
}

// DeleteShared implements SharedState.
func (s *FileStore) DeleteShared(_ context.Context, name string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.shared[name]; !ok {
		return nil
	}
	delete(s.shared, name)
	return s.persistLocked()
}
