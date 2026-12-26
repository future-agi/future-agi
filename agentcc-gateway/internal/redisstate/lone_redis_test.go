package redisstate

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// toldRedis is a stand-in that says about itself what a test tells it to.
type toldRedis struct {
	ln    net.Listener
	id    atomic.Pointer[string] // its run id
	more  atomic.Pointer[string] // lines that INFO has in place of those of a lone Redis
	delay atomic.Int64           // before an answer to INFO
	asked atomic.Int64           // how often INFO replication came
	lost  atomic.Int64           // commands on a connection that is dead

	refusal  atomic.Pointer[string] // the answer to every write, nil when it takes them
	refusals atomic.Int64

	mu     sync.Mutex
	conns  map[net.Conn]*atomic.Bool // whether it is dead
	refuse bool
	silent bool
	sets   map[string]bool // "set member"
	sent   []string        // messages
}

func (s *toldRedis) sentMessages() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.sent...)
}

const zeros = "0000000000000000000000000000000000000000"

func newToldRedis(t *testing.T) *toldRedis {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	s := &toldRedis{ln: ln, conns: map[net.Conn]*atomic.Bool{}, sets: map[string]bool{}}
	s.say("one", "")
	t.Cleanup(func() { ln.Close(); s.away(true, false) })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			s.mu.Lock()
			dead := &atomic.Bool{}
			dead.Store(s.silent)
			if s.refuse {
				conn.Close()
			} else {
				s.conns[conn] = dead
				go s.serve(conn, dead)
			}
			s.mu.Unlock()
		}
	}()
	return s
}

func (s *toldRedis) say(id, more string) { s.id.Store(&id); s.more.Store(&more) }

// away ends every connection and lets none in, or leaves all without an answer for good.
// back is the end of that for connections that are made later.
func (s *toldRedis) away(refuse, silent bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.refuse, s.silent = refuse, silent
	for conn, dead := range s.conns {
		dead.Store(true)
		if refuse {
			conn.Close()
		}
	}
}

func (s *toldRedis) back() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.refuse, s.silent = false, false
}

func (s *toldRedis) serve(conn net.Conn, dead *atomic.Bool) {
	defer conn.Close()
	in := bufio.NewReader(conn)
	for {
		line, err := in.ReadString('\n')
		if err != nil {
			return
		}
		n, _ := strconv.Atoi(strings.Trim(line, "*\r\n"))
		words := make([]string, n)
		for i := range words {
			size, _ := in.ReadString('\n')
			l, _ := strconv.Atoi(strings.Trim(size, "$\r\n"))
			word := make([]byte, l+2)
			if _, err := io.ReadFull(in, word); err != nil {
				return
			}
			words[i] = strings.ToLower(string(word[:l]))
		}
		if dead.Load() {
			s.lost.Add(1)
			continue
		}
		io.WriteString(conn, s.answer(words))
	}
}

func (s *toldRedis) answer(words []string) string {
	bulk := func(text string) string { return fmt.Sprintf("$%d\r\n%s\r\n", len(text), text) }
	switch words[0] {
	case "ping":
		return "+PONG\r\n"
	case "get":
		return "$-1\r\n"
	case "set":
		return "+OK\r\n"
	case "sadd":
		if refusal := s.refusal.Load(); refusal != nil {
			s.refusals.Add(1)
			return *refusal
		}
		s.mu.Lock()
		defer s.mu.Unlock()
		s.sets[words[1]+" "+words[2]] = true
		return ":1\r\n"
	case "sismember":
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.sets[words[1]+" "+words[2]] {
			return ":1\r\n"
		}
		return ":0\r\n"
	case "publish":
		s.mu.Lock()
		defer s.mu.Unlock()
		s.sent = append(s.sent, words[2])
		return ":1\r\n"
	case "info":
		if words[1] == "replication" {
			s.asked.Add(1)
		}
		more := *s.more.Load()
		if strings.HasPrefix(more, "-") {
			return more
		}
		if words[1] == "server" {
			return bulk("# Server\r\nredis_version:7.2.4\r\n" + given(more, "redis_mode", "standalone") + given(more, "run_id", *s.id.Load()))
		}
		time.Sleep(time.Duration(s.delay.Load()))
		return bulk("# Replication\r\n" + given(more, "role", "master") + given(more, "connected_slaves", "0") +
			given(more, "master_replid2", zeros) + given(more, "repl_backlog_active", "0"))
	}
	return "-ERR unknown command\r\n"
}

// given is the line of a field: the one in more, or that of a lone Redis.
func given(more, field, alone string) string {
	for line := range strings.Lines(more) {
		if strings.HasPrefix(line, field+":") {
			return strings.TrimSpace(line) + "\r\n"
		}
	}
	return field + ":" + alone + "\r\n"
}

func (s *toldRedis) client(t *testing.T) *Client {
	t.Helper()
	c, err := NewClient(Config{Address: s.ln.Addr().String(), Timeout: 100 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { c.Close() })
	return c
}

func readNothing(c *Client) error {
	return c.Do(func(rdb redis.UniversalClient) error { return rdb.Get(bg, "nothing").Err() })
}

// learned makes calls until the client has asked the server what it is.
func learned(t *testing.T, s *toldRedis, c *Client) {
	t.Helper()
	before := s.asked.Load()
	if err := readNothing(c); !errors.Is(err, redis.Nil) {
		t.Fatal(err)
	}
	c.lone.mu.Lock()
	c.lone.mu.Unlock() //nolint:staticcheck // the question was added under it
	c.lone.asking.Wait()
	if s.asked.Load() == before {
		t.Fatal("the server was not asked")
	}
}

func opensBy(t *testing.T, c *Client, call func(*Client) error) {
	t.Helper()
	for range 3 {
		if err := call(c); err == nil || errors.Is(err, redis.Nil) || errors.Is(err, ErrCircuitOpen) {
			t.Fatalf("while Redis is away: %v", err)
		}
	}
	if !c.breaker.open() {
		t.Fatal("the breaker is closed")
	}
}

// A lone Redis that was away for a moment gets calls again about a second after it is
// back: when it refused its connections, and when they are dead and nobody said so.
func TestALoneRedisIsBackWithinASecond(t *testing.T) {
	for name, silent := range map[string]bool{"refused": false, "silent": true} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newToldRedis(t)
			c := s.client(t)
			own := c.WithOwnBreaker()
			learned(t, s, c)
			conns := make([]*redis.Conn, 5) // idle ones
			for i := range conns {
				conns[i] = c.Redis().(*redis.Client).Conn()
				if err := conns[i].Ping(bg).Err(); err != nil {
					t.Fatal(err)
				}
			}
			for _, conn := range conns {
				conn.Close()
			}

			s.away(!silent, silent)
			lose := func(c *Client) error { return c.Do(func(redis.UniversalClient) error { return io.EOF }) }
			opensBy(t, c, lose) // the idle connections are still there
			opensBy(t, own, lose)
			time.Sleep(2500 * time.Millisecond)
			if c.Available() || own.Available() {
				t.Fatal("a call may go to a Redis that is away")
			}
			s.back()
			lost, back := s.lost.Load(), time.Now()
			for _, client := range []*Client{c, own} {
				for errors.Is(readNothing(client), ErrCircuitOpen) {
					if time.Since(back) > 3*time.Second {
						t.Fatal("no call is served")
					}
					time.Sleep(5 * time.Millisecond)
				}
				if took := time.Since(back); took > loneAskEvery+loneSettle+300*time.Millisecond {
					t.Errorf("the first call was served after %v", took)
				}
				for range 6 {
					if err := readNothing(client); !errors.Is(err, redis.Nil) {
						t.Errorf("a call after that: %v", err)
					}
				}
			}
			// A question can have been on its way.
			if got := s.lost.Load() - lost; got > 2 {
				t.Errorf("%d commands went over connections from before", got)
			}
		})
	}
}

// Every other Redis has the breaker's cooldown alone.
func TestOnlyALoneRedisIsAsked(t *testing.T) {
	const noPermission = "-NOPERM this user has no permissions to run the 'info' command\r\n"
	for name, tc := range map[string]struct {
		before, after, id string
		prepare           func(*toldRedis, *Client)
	}{
		"it has a replica":                      {before: "connected_slaves:1"},
		"it had one a moment ago":               {before: "repl_backlog_active:1"},
		"it took over from another":             {before: "master_replid2:" + strings.Repeat("a", 40)},
		"it is a replica":                       {before: "role:slave"},
		"it is a part of a cluster":             {before: "redis_mode:cluster"},
		"it does not say how it runs":           {before: "redis_mode:"},
		"it does not say what it had":           {before: "master_replid2:"},
		"the user may not ask":                  {before: noPermission},
		"another one answers":                   {id: "two"},
		"it has a replica when it is back":      {after: "connected_slaves:1"},
		"it is a replica when it is back":       {after: "role:slave"},
		"it loads its data when it is back":     {after: "-LOADING Redis is loading the dataset in memory\r\n"},
		"it needs too long for its answer":      {prepare: func(s *toldRedis, _ *Client) { s.delay.Store(int64(loneAskWait + 100*time.Millisecond)) }},
		"the last answer is too old":            {prepare: func(_ *toldRedis, c *Client) { c.lone.at = c.lone.at.Add(-loneKnownFor) }},
		"a question has closed it a moment ago": {prepare: func(_ *toldRedis, c *Client) { c.breaker.closeAnswered() }},
		"it had a replica once": {before: "connected_slaves:1", prepare: func(s *toldRedis, c *Client) {
			s.say("one", "")
			c.lone.learned.Store(0)
			_ = readNothing(c) // it is alone now, but it was not, and is not asked again
			if c.lone.asking.Wait(); s.asked.Load() != 1 {
				t.Error("the server was asked again")
			}
		}},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newToldRedis(t)
			s.say("one", tc.before)
			c := s.client(t)
			learned(t, s, c)
			if tc.prepare != nil {
				tc.prepare(s, c)
			}
			s.away(true, false)
			opensBy(t, c, readNothing)
			s.say("one"+tc.id, tc.after)
			s.back()
			for start := time.Now(); time.Since(start) < 2300*time.Millisecond; time.Sleep(20 * time.Millisecond) {
				if err := readNothing(c); !errors.Is(err, ErrCircuitOpen) || c.Available() {
					t.Fatalf("after %v: %v, available = %v", time.Since(start), err, c.Available())
				}
			}
			endCooldown(c) // and then it is as before
			if err := readNothing(c); !errors.Is(err, redis.Nil) || !c.Available() {
				t.Fatalf("after the cooldown: %v, available = %v", err, c.Available())
			}
		})
	}
}

// A replica's refusal among the failures, or while the server is asked, leaves the breaker
// its cooldown.
func TestAReplicasRefusalEndsTheQuestions(t *testing.T) {
	readOnly := func(c *Client) error {
		return c.Do(func(redis.UniversalClient) error {
			return replyError("READONLY You can't write against a read only replica.")
		})
	}
	for name, open := range map[string]func(*testing.T, *Client){
		"before": func(t *testing.T, c *Client) { opensBy(t, c, readOnly) },
		"after": func(t *testing.T, c *Client) {
			opensBy(t, c, func(c *Client) error { return c.Do(func(redis.UniversalClient) error { return io.EOF }) })
			c.breaker.record(replyError("READONLY You can't write against a read only replica."))
		},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newToldRedis(t)
			c := s.client(t)
			learned(t, s, c)
			open(t, c)
			if time.Sleep(1500 * time.Millisecond); !c.breaker.open() {
				t.Fatal("the breaker has closed")
			}
			if asked := s.asked.Load(); asked != 1 {
				t.Fatalf("the server was asked %d times", asked-1)
			}
		})
	}
}

// The questions end when the breaker has closed without them, and when its client is
// closed. A replica's refusal is forgotten once Redis has answered a call.
func TestTheQuestionsEndWithTheirReason(t *testing.T) {
	lose := func(c *Client) error { return c.Do(func(redis.UniversalClient) error { return io.EOF }) }
	for name, tc := range map[string]struct {
		after func(c, own *Client)
		want  int64
	}{
		"a late answer":    {func(_, own *Client) { own.breaker.record(nil) }, 0},
		"a closed client":  {func(_, own *Client) { own.Close() }, 0},
		"nothing happened": {func(*Client, *Client) {}, 1},
		"a refusal before the last answer": {func(_, own *Client) {
			own.breaker.record(nil)
			own.breaker.record(replyError("READONLY You can't write against a read only replica."))
			own.breaker.record(nil)
			_, _, _ = lose(own), lose(own), lose(own)
		}, 1},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newToldRedis(t)
			c := s.client(t)
			learned(t, s, c)
			own := c.WithOwnBreaker()
			opensBy(t, own, lose)
			tc.after(c, own)
			if time.Sleep(1500 * time.Millisecond); s.asked.Load() != 1+tc.want {
				t.Fatalf("the server was asked %d times, want %d", s.asked.Load()-1, tc.want)
			}
		})
	}
}

type replyError string

func (e replyError) Error() string { return string(e) }
func (replyError) RedisError()     {}

// A call that was sent before the server answered says nothing about it now. One that was
// sent later does, and then the breaker has its cooldown.
func TestCallsFromBeforeTheAnswerDoNotCount(t *testing.T) {
	s := newToldRedis(t)
	c := s.client(t)
	learned(t, s, c)
	for range 5 {
		_ = c.Do(func(redis.UniversalClient) error { c.breaker.closeAnswered(); return io.EOF })
	}
	if got := c.breaker.failures.Load(); got != 0 {
		t.Fatalf("%d failures are counted", got)
	}
	_ = c.Do(func(redis.UniversalClient) error {
		c.breaker.closeAnswered()
		return replyError("READONLY You can't write against a read only replica.")
	})
	if got := c.breaker.failures.Load(); got != 1 {
		t.Fatalf("a replica's refusal: %d failures are counted, want 1", got)
	}
	_ = readNothing(c)
	opensBy(t, c, func(c *Client) error { return c.Do(func(redis.UniversalClient) error { return io.EOF }) })
}

// The server is asked once in ten seconds while calls are served and once a second while
// it is away, and not at all by a client that is closed.
func TestHowOftenTheServerIsAsked(t *testing.T) {
	s := newToldRedis(t)
	c := s.client(t)
	learned(t, s, c)
	for range 50 {
		_ = readNothing(c)
	}
	c.lone.learned.Add(-int64(loneLearnEvery))
	learned(t, s, c)
	if asked := s.asked.Load(); asked != 2 {
		t.Fatalf("asked %d times, want 2", asked)
	}
	s.away(false, true)
	opensBy(t, c, readNothing)
	lost := s.lost.Load()
	time.Sleep(3200 * time.Millisecond)
	if got := s.lost.Load() - lost; got != 3 { // none gets further than the greeting
		t.Errorf("%d commands in 3 seconds, want 3", got)
	}
	start := time.Now()
	c.Close()
	if took := time.Since(start); took > 200*time.Millisecond { // it waits for no answer
		t.Errorf("Close took %v", took)
	}
	lost = s.lost.Load()
	time.Sleep(1200 * time.Millisecond)
	if got := s.lost.Load() - lost; got != 0 {
		t.Errorf("%d commands after Close", got)
	}
}

// A server that cannot say now what it is has not said that it has company. One that does
// not let the user ask, or that has company, is not asked again.
func TestAnAnswerThatDoesNotSay(t *testing.T) {
	for answer, tc := range map[string]struct {
		asked int64 // once more when a call is served
		quick bool  // after an outage that follows
	}{
		"-BUSY Redis is busy running a script. You can only call SCRIPT KILL.\r\n": {1, true},
		"-LOADING Redis is loading the dataset in memory\r\n":                      {1, true},
		"-NOPERM this user has no permissions to run the 'info' command\r\n":       {0, false},
		"connected_slaves:1": {0, false},
	} {
		t.Run(answer, func(t *testing.T) {
			t.Parallel()
			s := newToldRedis(t)
			c := s.client(t)
			learned(t, s, c)
			s.say("one", answer)
			c.lone.learned.Store(0)
			learned(t, s, c)
			s.say("one", "")
			c.lone.learned.Store(0)
			before := s.asked.Load()
			_ = readNothing(c)
			time.Sleep(50 * time.Millisecond)
			if asked := s.asked.Load() - before; asked != tc.asked {
				t.Errorf("asked %d times more, want %d", asked, tc.asked)
			}
			s.away(true, false)
			opensBy(t, c, readNothing)
			s.back()
			time.Sleep(loneAskEvery + loneSettle + 300*time.Millisecond)
			if c.breaker.open() == tc.quick {
				t.Errorf("after an outage the breaker is open: %t", !tc.quick)
			}
		})
	}
}

// What answers after an outage is the server from then on, and a call that failed is no
// reason to ask.
func TestTheServerAfterAnOutageIsTheOneThatIsKnown(t *testing.T) {
	s := newToldRedis(t)
	c := s.client(t)
	learned(t, s, c)
	outage := func(id string) {
		t.Helper()
		s.away(true, false)
		opensBy(t, c, readNothing)
		s.say(id, "")
		s.back()
		time.Sleep(loneAskEvery + loneSettle + 300*time.Millisecond)
		if !c.breaker.open() {
			t.Fatalf("calls go on at %s", id)
		}
		endCooldown(c)
		_ = readNothing(c)
	}
	outage("two") // another one, and with the next outage the first is another one again
	outage("one")

	c.lone.learned.Store(0)
	before := s.asked.Load()
	_ = c.Do(func(redis.UniversalClient) error { return io.EOF })
	time.Sleep(50 * time.Millisecond)
	if s.asked.Load() != before {
		t.Error("the server was asked after a call that failed")
	}
}

// Close ends a question that waits for its answer, and waits for its end.
func TestCloseEndsAQuestion(t *testing.T) {
	s := newToldRedis(t)
	c := s.client(t)
	learned(t, s, c)
	s.away(false, true)
	ended := make(chan struct{})
	c.lone.run(func() { _, _ = c.lone.ask(); time.Sleep(20 * time.Millisecond); close(ended) })
	time.Sleep(20 * time.Millisecond)
	start := time.Now()
	c.Close()
	select {
	case <-ended:
	default:
		t.Error("Close did not wait")
	}
	if took := time.Since(start); took > 200*time.Millisecond {
		t.Errorf("Close took %v", took)
	}
}

// Two questions can be on their way at once, and the older answer can come last.
func TestAServerThatHadCompanyIsNotAloneAnyMore(t *testing.T) {
	l := newLoneRedis(Config{})
	if l.note("one"); l.known() != "one" {
		t.Fatal("a lone server is not known")
	}
	l.note("")
	if l.note("one"); l.known() != "" {
		t.Error("a server that had company counts as alone")
	}
}

func TestLoneRunID(t *testing.T) {
	const alone = "role:master\r\nconnected_slaves:0\r\nmaster_replid2:" + zeros + "\r\nrepl_backlog_active:0\r\n"
	for info, want := range map[string]string{
		"redis_mode:standalone\r\nrun_id:a1\r\n" + alone:                                "a1",
		"server_mode:standalone\r\nrun_id:a1\r\n" + alone:                               "a1",
		"redis_mode:sentinel\r\nrun_id:a1\r\n" + alone:                                  "",
		"redis_mode:standalone\r\n" + alone:                                             "",
		"redis_mode:standalone\r\nrun_id:a1\r\n":                                        "",
		"redis_mode:standalone\r\nrun_id:a1\r\n" + strings.Replace(alone, "0", "10", 1): "",
		"": "",
	} {
		if got := loneRunID(info); got != want {
			t.Errorf("%q: %q, want %q", info, got, want)
		}
	}
}
