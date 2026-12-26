package redisstate

import (
	"context"
	"log/slog"
	"net"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/redis/go-redis/v9"
)

// A lone Redis has no replica and is itself none, so after an outage the same server is
// back, or none. While the breaker is open the gateway asks such a server once a second,
// beside the calls, whether it is there again, and closes the breaker when it is. For
// every other Redis the breaker's own cooldown decides alone.
const (
	loneAskEvery = time.Second
	// loneAskWait is how long a question may take, with its connection. A server that
	// needs longer is not yet one to send calls to.
	loneAskWait = 500 * time.Millisecond
	// loneSettle is the time between the answer and the first call. What another gateway
	// owed is written by then (owe).
	loneSettle = 250 * time.Millisecond
	// loneLearnEvery is how often a server that answers calls is asked, and loneKnownFor
	// how old the last answer may be when the breaker opens.
	loneLearnEvery = 10 * time.Second
	loneKnownFor   = 30 * time.Second
	// loneSteadyFor is how long after a question closed it a breaker that opens again
	// only has its cooldown: a server that answers a question and not the calls after it
	// needs the longer rest.
	loneSteadyFor = time.Minute
)

// loneRedis knows whether the server at an address is a lone one. A client that was not
// made by NewClient or NewResilientClient has none (nil), and only its cooldown.
type loneRedis struct {
	cfg     Config
	ctx     context.Context // until close
	stop    context.CancelFunc
	learned atomic.Int64 // when it was asked last, in unix nanoseconds

	mu      sync.Mutex
	closed  bool
	asking  sync.WaitGroup
	runID   string      // of the lone server that answered last; "" when it was no such server
	at      time.Time   // of that answer
	company atomic.Bool // a server at this address was once not alone, or does not say
}

func newLoneRedis(cfg Config) *loneRedis {
	l := &loneRedis{cfg: cfg}
	l.ctx, l.stop = context.WithCancel(context.Background())
	return l
}

// run starts f beside the calls, unless the client is closing.
func (l *loneRedis) run(f func()) (started bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if !l.closed {
		l.asking.Go(f)
	}
	return !l.closed
}

func (l *loneRedis) close() {
	if l == nil {
		return
	}
	l.mu.Lock()
	l.closed = true
	l.mu.Unlock()
	l.stop()
	l.asking.Wait()
}

// on runs f with a new connection, which leads to where the address leads now.
func (l *loneRedis) on(ctx context.Context, f func(context.Context, *redis.Client) error) error {
	ctx, cancel := context.WithTimeout(ctx, loneAskWait)
	defer cancel()
	conn, err := (&net.Dialer{}).DialContext(ctx, "tcp", l.cfg.Address)
	if err != nil {
		return err
	}
	client := redis.NewClient(&redis.Options{
		Addr: l.cfg.Address, Password: l.cfg.Password, DB: l.cfg.DB, PoolSize: 1, MaxRetries: -1, DialerRetries: 1,
		Dialer:      func(context.Context, string, string) (net.Conn, error) { return conn, nil },
		ReadTimeout: loneAskWait, WriteTimeout: loneAskWait, ContextTimeoutEnabled: true,
	})
	defer client.Close()
	defer conn.Close()
	defer context.AfterFunc(ctx, func() { conn.Close() })() // also while it waits for an answer
	return f(ctx, client)
}

// ask returns the run id of the server when it is a lone one, and "" for any other that
// answers, also when it does not let this user ask. The error is that of one which does
// not say in time, or not now, as while it loads its data or runs a long script.
func (l *loneRedis) ask() (runID string, err error) {
	var server, replication *redis.StringCmd
	err = l.on(l.ctx, func(ctx context.Context, rdb *redis.Client) error {
		_, err := rdb.Pipelined(ctx, func(p redis.Pipeliner) error {
			server, replication = p.Info(ctx, "server"), p.Info(ctx, "replication")
			return nil
		})
		return err
	})
	if redis.IsPermissionError(err) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	return loneRunID(server.Val() + "\r\n" + replication.Val()), nil
}

// loneRunID reads the server and the replication part of INFO. The server keeps a backlog
// for some time after its last replica has gone, and the id of the primary that it took
// over from.
func loneRunID(info string) string {
	fields := map[string]string{}
	for line := range strings.Lines(info) {
		if name, value, ok := strings.Cut(strings.TrimSpace(line), ":"); ok {
			fields[name] = value
		}
	}
	alone := fields["role"] == "master" && fields["connected_slaves"] == "0" && fields["repl_backlog_active"] == "0" &&
		fields["master_replid2"] != "" && strings.Trim(fields["master_replid2"], "0") == "" &&
		(fields["redis_mode"] == "standalone" || fields["server_mode"] == "standalone")
	if !alone {
		return ""
	}
	return fields["run_id"]
}

// learn asks a server that has answered a call, now and then.
func (l *loneRedis) learn() {
	if l == nil || l.company.Load() { // no answer would be used any more
		return
	}
	now, before := time.Now().UnixNano(), l.learned.Load()
	if now-before < int64(loneLearnEvery) || !l.learned.CompareAndSwap(before, now) {
		return
	}
	l.run(func() {
		if runID, err := l.ask(); err == nil {
			l.note(runID)
		}
	})
}

func (l *loneRedis) note(runID string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.runID, l.at = runID, time.Now()
	if runID == "" {
		l.company.Store(true)
	}
}

// known returns the run id of the lone server that answered until now, or "".
func (l *loneRedis) known() string {
	if l == nil {
		return ""
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.company.Load() || time.Since(l.at) > loneKnownFor {
		return ""
	}
	return l.runID
}

// askWhileOpen is called when lost connections have opened the breaker. When the server
// was a lone one, it is asked until it answers or the breaker has closed. Another
// server's answer, or one that is no lone server any more, ends the questions.
func (c *Client) askWhileOpen() {
	lone, opening := c.poolOwner().lone, c.breaker.openings.Load()
	runID := lone.known()
	if runID == "" || time.Since(time.Unix(0, c.breaker.answeredAt.Load())) < loneSteadyFor {
		return
	}
	lone.run(func() {
		next := time.NewTicker(loneAskEvery)
		defer next.Stop()
		for {
			select {
			case <-lone.ctx.Done():
				return
			case <-next.C:
			}
			if c.closed.Load() || c.breaker.openings.Load() != opening || !c.breaker.tripped() || c.breaker.refused.Load() {
				return
			}
			found, err := lone.ask()
			if err != nil {
				continue
			}
			if lone.note(found); found != runID {
				return
			}
			select {
			case <-lone.ctx.Done():
				return
			case <-time.After(loneSettle):
			}
			if c.breaker.openings.Load() == opening && c.breaker.tripped() && !c.breaker.refused.Load() {
				c.order.dropIdle() // an outage without a word leaves dead ones
				c.breaker.closeAnswered()
			}
			return
		}
	})
}

var lastReplicaWarn atomic.Int64

// warnReplica says why the breaker is open, at most once a minute.
func (c *Client) warnReplica() {
	if oncePerMinute(&lastReplicaWarn) {
		slog.Warn("redis at this address is a read-only replica: writes fail, and calls with an API key are refused while it stays one", "address", c.address)
	}
}
