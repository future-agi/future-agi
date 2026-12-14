package auth

import "github.com/redis/go-redis/v9"

// NewRedisClient makes quota and billing deadlines apply to socket I/O.
func NewRedisClient(addr, password string) *redis.Client {
	return redis.NewClient(&redis.Options{
		Addr:                  addr,
		Password:              password,
		ContextTimeoutEnabled: true,
	})
}
