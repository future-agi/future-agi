package redisstate

import (
	"bytes"
	"context"
	"errors"
	"net"
	"sync/atomic"
	"syscall"

	"github.com/redis/go-redis/v9"
)

// When Redis hands over, its old primary becomes a read-only replica, and the
// connections that were made before still lead to it. Each of them fails a call with
// READONLY, and also a probe of the open breaker, so that it stays open although the
// new primary answers. go-redis drops the one connection that got the answer. So the
// idle ones that are older are dropped here too.
//
// One that is in use is left alone: no command is cut off and sent again.

// connOrder numbers the connections of one client in the order they were made.
type connOrder struct {
	made atomic.Int64
	old  atomic.Int64 // the connections up to this one lead to an old primary
}

var errOldPrimary = errors.New("the connection leads to an old primary")

var readOnlyReply = []byte("-READONLY ")

func (o *connOrder) dialHook(next redis.DialHook) redis.DialHook {
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		conn, err := next(ctx, network, addr)
		if raw, ok := conn.(syscall.Conn); ok && err == nil {
			return &orderedConn{Conn: conn, raw: raw, order: o, number: o.made.Add(1)}, nil
		}
		return conn, err
	}
}

type orderedConn struct {
	net.Conn
	raw    syscall.Conn
	order  *connOrder
	number int64
	asked  atomic.Bool // a command was written, and nothing of its answer read
}

func (c *orderedConn) Write(b []byte) (int, error) {
	c.asked.Store(true)
	return c.Conn.Write(b)
}

// Read looks at the beginning of an answer only: a stored value can hold any text.
func (c *orderedConn) Read(b []byte) (int, error) {
	n, err := c.Conn.Read(b)
	if n > 0 && c.asked.Swap(false) && bytes.HasPrefix(b[:n], readOnlyReply) {
		for old := c.order.old.Load(); old < c.number && !c.order.old.CompareAndSwap(old, c.number); {
			old = c.order.old.Load()
		}
	}
	return n, err
}

// SyscallConn is what go-redis asks for when it takes an idle connection from its
// pool, to see whether it is alive. It drops the connection on an error.
func (c *orderedConn) SyscallConn() (syscall.RawConn, error) {
	if c.number <= c.order.old.Load() {
		return nil, errOldPrimary
	}
	return c.raw.SyscallConn()
}
