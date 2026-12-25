package redisstate

import (
	"bytes"
	"context"
	"errors"
	"net"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/redis/go-redis/v9"
)

// When Redis hands over, its old primary becomes a read-only replica, and the
// connections that were made before still lead to it. Each of them fails a call with
// READONLY, and also a probe of the open breaker, so that it stays open although the
// new primary answers. go-redis drops the one connection that got the answer. So the
// idle ones that are older are dropped here too.
//
// One that is in use is left alone: no command is cut off and sent again.
//
// An address can also lead to the primary and to a replica in turn. There a refused
// connection says nothing about the older ones, and dropping them each time would never
// end. So a refused connection that was made after the first refusal drops only itself
// for some seconds, and it drops no others at all when an older one had a write accepted
// since it was made.

// oldPrimaryRest is how long, after a first refusal, newer connections that are refused
// drop only themselves.
const oldPrimaryRest = 5 * time.Second

// connOrder numbers the connections of one client in the order they were made.
type connOrder struct {
	made atomic.Int64
	old  atomic.Int64 // the connections up to this one lead to an old primary

	mu      sync.Mutex
	open    map[*orderedConn]struct{}
	writer  atomic.Int64 // the connection on which a write was accepted last
	refused time.Time    // the first refusal
	last    int64        // the newest connection then
}

// readOnly takes note that connection number was refused as one to a replica.
func (o *connOrder) readOnly(number int64) {
	o.mu.Lock()
	defer o.mu.Unlock()
	for conn := range o.open {
		if conn.number < number && conn.wrote.Load() >= number {
			return
		}
	}
	if time.Since(o.refused) >= oldPrimaryRest {
		o.refused, o.last = time.Now(), o.made.Load()
	}
	if number <= o.last {
		o.old.Store(max(o.old.Load(), number))
	}
}

var errOldPrimary = errors.New("the connection leads to an old primary")

var readOnlyReply = []byte("-READONLY ")

// primaryFound is called when a write was accepted again after a replica had opened the
// breaker. The connections that were made before the one it went over can lead to that
// replica still, and a read would not notice.
func (o *connOrder) primaryFound() {
	if o == nil {
		return
	}
	o.mu.Lock()
	defer o.mu.Unlock()
	o.old.Store(max(o.old.Load(), o.writer.Load()-1))
}

func (o *connOrder) dialHook(next redis.DialHook) redis.DialHook {
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		conn, err := next(ctx, network, addr)
		raw, ok := conn.(syscall.Conn)
		if !ok || err != nil {
			return conn, err
		}
		o.mu.Lock()
		defer o.mu.Unlock()
		ordered := &orderedConn{Conn: conn, raw: raw, order: o, number: o.made.Add(1)}
		if o.open == nil {
			o.open = map[*orderedConn]struct{}{}
		}
		o.open[ordered] = struct{}{}
		return ordered, nil
	}
}

type orderedConn struct {
	net.Conn
	raw    syscall.Conn
	order  *connOrder
	number int64
	asked  atomic.Bool  // a command was written, and nothing of its answer read
	writes atomic.Bool  // that command is one that a replica refuses
	wrote  atomic.Int64 // the newest connection when such a command was last accepted here
}

func (c *orderedConn) Close() error {
	c.order.mu.Lock()
	delete(c.order.open, c)
	c.order.mu.Unlock()
	return c.Conn.Close()
}

func (c *orderedConn) Write(b []byte) (int, error) {
	c.writes.Store(plainWrites[commandName(b)])
	c.asked.Store(true)
	return c.Conn.Write(b)
}

// plainWrites are commands that write and nothing else. A script can write or not, so
// its answer says nothing about the server.
var plainWrites = map[string]bool{
	"set": true, "setex": true, "psetex": true, "setnx": true, "del": true, "unlink": true, "expire": true, "pexpire": true,
	"incr": true, "incrby": true, "incrbyfloat": true, "decr": true, "decrby": true, "hset": true, "hdel": true, "hincrby": true,
	"sadd": true, "srem": true, "zadd": true, "zrem": true, "lpush": true, "rpush": true, "ltrim": true,
}

// commandName is the name of the first command in b: "*3\r\n$3\r\nset\r\n...".
func commandName(b []byte) string {
	if len(b) == 0 || b[0] != '*' {
		return ""
	}
	for range 2 { // the number of its parts, and the length of the first
		_, rest, ok := bytes.Cut(b[:min(len(b), 64)], []byte("\r\n"))
		if !ok {
			return ""
		}
		b = rest
	}
	name, _, _ := bytes.Cut(b, []byte("\r\n"))
	return strings.ToLower(string(name))
}

// Read looks at the beginning of an answer only: a stored value can hold any text.
func (c *orderedConn) Read(b []byte) (int, error) {
	n, err := c.Conn.Read(b)
	if n > 0 && c.asked.Swap(false) {
		switch {
		case bytes.HasPrefix(b[:n], readOnlyReply):
			c.order.readOnly(c.number)
		case c.writes.Load() && b[0] != '-':
			c.wrote.Store(c.order.made.Load())
			c.order.writer.Store(c.number)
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
