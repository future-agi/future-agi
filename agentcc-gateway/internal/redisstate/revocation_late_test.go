package redisstate

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// lateAnswer answers every SISMEMBER once the time of its caller is over.
type lateAnswer struct{ revoked bool }

func (*lateAnswer) DialHook(next redis.DialHook) redis.DialHook { return next }
func (*lateAnswer) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}
func (a *lateAnswer) ProcessHook(redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		<-ctx.Done()
		cmd.(*redis.BoolCmd).SetVal(a.revoked)
		return nil
	}
}

// The key check decides what a late answer is worth, so it must get the answer.
func TestTheRevocationCheckReturnsAnAnswerThatComesLate(t *testing.T) {
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, _ *slowRedis, c *Client) {
		answer := &lateAnswer{}
		c.rdb.AddHook(answer)
		for _, revoked := range []bool{true, false} {
			answer.revoked = revoked
			ctx, cancel := context.WithTimeout(t.Context(), 20*time.Millisecond)
			got, err := NewKeyRevocationBroadcaster(c).CheckCredentialRevocation(ctx, "key-1", strings.Repeat("a", 64))
			cancel()
			if got != revoked || err != nil {
				t.Errorf("revoked = %t, err = %v, want %t from Redis", got, err, revoked)
			}
		}
	})
}
