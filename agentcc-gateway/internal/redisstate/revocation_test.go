package redisstate

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/redis/go-redis/v9"
)

// keyNoticeLog records the calls a KeyNoticeHandlers makes.
type keyNoticeLog struct {
	mu         sync.Mutex
	disables   []string
	updates    []string
	updated    []gatewayadmin.UpdateKeyRequest
	subscribed int
}

func (l *keyNoticeLog) handlers() KeyNoticeHandlers {
	return KeyNoticeHandlers{
		OnDisable: func(keyID string, version int64) {
			l.mu.Lock()
			defer l.mu.Unlock()
			l.disables = append(l.disables, keyID+"@"+strconv.FormatInt(version, 10))
		},
		OnUpdate: func(keyID string, version int64, update gatewayadmin.UpdateKeyRequest) {
			l.mu.Lock()
			defer l.mu.Unlock()
			l.updates = append(l.updates, keyID+"@"+strconv.FormatInt(version, 10))
			l.updated = append(l.updated, update)
		},
		OnSubscribed: func() {
			l.mu.Lock()
			defer l.mu.Unlock()
			l.subscribed++
		},
	}
}

func (l *keyNoticeLog) snapshot() (disables, updates []string, subscribed int) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return slices.Clone(l.disables), slices.Clone(l.updates), l.subscribed
}

// captureKeyNoticeLogs sends the default logger to a buffer for the rest of
// the test.
func captureKeyNoticeLogs(t *testing.T) *bytes.Buffer {
	t.Helper()
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &logs
}

// The JSON a replica publishes on the versioned channel: a disable carries
// op, id and sync_version only; an update carries the five fields of the
// update contract as well, with null for a field the notice left out and an
// empty list kept as one.
func TestKeyNoticeMessagesHaveTheirWireShape(t *testing.T) {
	disable, err := KeyDisableMessage("key_a", 3)
	if err != nil {
		t.Fatalf("KeyDisableMessage: %v", err)
	}
	if want := `{"op":"disable","id":"key_a","sync_version":3}`; disable != want {
		t.Errorf("disable = %s, want %s", disable, want)
	}

	name := "k"
	update, err := KeyUpdateMessage("key_a", 4, gatewayadmin.UpdateKeyRequest{
		Name:      &name,
		Models:    []string{"gpt-4o-mini"},
		Providers: []string{},
		Metadata:  map[string]string{"org_id": "org-1"},
	})
	if err != nil {
		t.Fatalf("KeyUpdateMessage: %v", err)
	}
	want := `{"op":"update","id":"key_a","sync_version":4,"name":"k","owner":null,` +
		`"models":["gpt-4o-mini"],"providers":[],"metadata":{"org_id":"org-1"}}`
	if update != want {
		t.Errorf("update = %s, want %s", update, want)
	}
}

// A message on either channel reaches the handlers: a bare id as a disable
// at version 0, a versioned disable with its version, and an update with its
// version and fields as published, an empty list staying empty and a missing
// field staying missing.
func TestDeliverAppliesEachKindOfMessage(t *testing.T) {
	var log keyNoticeLog
	h := log.handlers()
	name := "k"
	update, err := KeyUpdateMessage("key_u", 5, gatewayadmin.UpdateKeyRequest{
		Name:      &name,
		Providers: []string{},
		Metadata:  map[string]string{"org_id": "org-1"},
	})
	if err != nil {
		t.Fatalf("KeyUpdateMessage: %v", err)
	}
	disable, err := KeyDisableMessage("key_d", 3)
	if err != nil {
		t.Fatalf("KeyDisableMessage: %v", err)
	}

	h.Deliver(KeyRevocationChannel, "key_bare")
	h.Deliver(KeyVersionedChannel, disable)
	h.Deliver(KeyVersionedChannel, update)

	disables, updates, _ := log.snapshot()
	if want := []string{"key_bare@0", "key_d@3"}; !slices.Equal(disables, want) {
		t.Errorf("disables = %v, want %v", disables, want)
	}
	if want := []string{"key_u@5"}; !slices.Equal(updates, want) {
		t.Fatalf("updates = %v, want %v", updates, want)
	}
	got := log.updated[0]
	if got.Name == nil || *got.Name != "k" || got.Owner != nil || got.Models != nil ||
		got.Providers == nil || len(got.Providers) != 0 || got.Metadata["org_id"] != "org-1" {
		t.Errorf("update fields = %+v, want name k, owner and models missing, providers empty, metadata org-1", got)
	}
}

// A message on the versioned channel that is not JSON, has no id, an unknown
// op, or a sync_version missing or below 1 is dropped, and logged by its
// channel name only, never its payload.
func TestDeliverDropsMalformedMessagesAndLogsTheChannelOnly(t *testing.T) {
	logs := captureKeyNoticeLogs(t)
	var log keyNoticeLog
	h := log.handlers()
	const marker = "key_marker_7f3a"
	for _, payload := range []string{
		"not json " + marker,
		`{"op":"disable","sync_version":2,"name":"` + marker + `"}`,
		`{"op":"disable","id":"` + marker + `","sync_version":0}`,
		`{"op":"disable","id":"` + marker + `"}`,
		`{"op":"update","id":"` + marker + `","sync_version":-4}`,
		`{"op":"rename","id":"` + marker + `","sync_version":2}`,
		`{"op":"disable","id":"` + marker + `","sync_version":"2"}`,
	} {
		h.Deliver(KeyVersionedChannel, payload)
	}
	h.Deliver(KeyRevocationChannel, "")

	disables, updates, _ := log.snapshot()
	if len(disables) != 0 || len(updates) != 0 {
		t.Errorf("malformed messages reached the handlers: disables %v, updates %v", disables, updates)
	}
	out := logs.String()
	if n := strings.Count(out, "key notice dropped"); n != 7 {
		t.Errorf("%d drop log lines, want 7:\n%s", n, out)
	}
	if !strings.Contains(out, KeyVersionedChannel) {
		t.Errorf("drop log does not name the channel:\n%s", out)
	}
	if strings.Contains(out, marker) {
		t.Errorf("drop log carries the payload:\n%s", out)
	}
}

// OnSubscribed is called once per (re)subscribe: on the confirmation of the
// versioned channel, which comes with the bare channel's from one SUBSCRIBE
// in either order. Other confirmations and messages do not call it.
func TestReceiveCallsOnSubscribedOncePerSubscribe(t *testing.T) {
	var log keyNoticeLog
	h := log.handlers()

	h.Receive(&redis.Subscription{Kind: "subscribe", Channel: KeyRevocationChannel, Count: 1})
	h.Receive(&redis.Subscription{Kind: "subscribe", Channel: KeyVersionedChannel, Count: 2})
	if _, _, n := log.snapshot(); n != 1 {
		t.Fatalf("OnSubscribed calls after a subscribe = %d, want 1", n)
	}

	h.Receive(&redis.Subscription{Kind: "subscribe", Channel: KeyVersionedChannel, Count: 1})
	h.Receive(&redis.Subscription{Kind: "subscribe", Channel: KeyRevocationChannel, Count: 2})
	if _, _, n := log.snapshot(); n != 2 {
		t.Fatalf("OnSubscribed calls after a resubscribe in the other order = %d, want 2", n)
	}

	h.Receive(&redis.Subscription{Kind: "unsubscribe", Channel: KeyVersionedChannel, Count: 0})
	h.Receive(&redis.Message{Channel: KeyRevocationChannel, Payload: "key_a"})
	disables, _, n := log.snapshot()
	if n != 2 {
		t.Errorf("OnSubscribed calls = %d after an unsubscribe and a message, want still 2", n)
	}
	if !slices.Equal(disables, []string{"key_a@0"}) {
		t.Errorf("disables = %v, want the message applied", disables)
	}
}

// openBreakerClient is a Client whose circuit breaker is open, so every call
// fails with ErrCircuitOpen before it reaches Redis.
func openBreakerClient() *Client {
	c := &Client{breaker: newCircuitBreaker(1, time.Hour)}
	c.breaker.recordFailure()
	return c
}

// A publish that does not reach the broker returns its error, for a disable
// with or without a version and for an update, so the handler can answer
// that the notice was not broadcast.
func TestPublishReturnsTheErrorWhenTheBrokerIsUnavailable(t *testing.T) {
	b := NewKeyRevocationBroadcaster(openBreakerClient())
	ctx := context.Background()
	name := "k"

	for label, err := range map[string]error{
		"versioned disable":   b.PublishDisable(ctx, "key_a", 2),
		"unversioned disable": b.PublishDisable(ctx, "key_a", 0),
		"update":              b.PublishUpdate(ctx, "key_a", 3, gatewayadmin.UpdateKeyRequest{Name: &name}),
	} {
		if !errors.Is(err, ErrCircuitOpen) {
			t.Errorf("%s = %v, want ErrCircuitOpen", label, err)
		}
	}
}

// Against a real Redis (TEST_REDIS_ADDR): what one broadcaster publishes
// reaches another's subscriber, a disable on both channels and an update on
// the versioned one, after the subscriber's OnSubscribed.
func TestKeyNoticesRoundTripThroughRedis(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	client, err := NewClient(Config{Address: addr, Timeout: time.Second})
	if err != nil {
		t.Skipf("Redis not available at %s: %v", addr, err)
	}
	t.Cleanup(func() { client.Close() })
	b := NewKeyRevocationBroadcaster(client)

	var log keyNoticeLog
	h := log.handlers()
	subscribed := make(chan struct{}, 4)
	onSubscribed := h.OnSubscribed
	h.OnSubscribed = func() {
		onSubscribed()
		subscribed <- struct{}{}
	}
	go b.Subscribe(t.Context(), h)
	select {
	case <-subscribed:
	case <-time.After(5 * time.Second):
		t.Fatal("the subscriber did not subscribe")
	}

	name := "k"
	if err := b.PublishDisable(context.Background(), "key_rt", 6); err != nil {
		t.Fatalf("PublishDisable: %v", err)
	}
	if err := b.PublishUpdate(context.Background(), "key_rt", 7, gatewayadmin.UpdateKeyRequest{Name: &name}); err != nil {
		t.Fatalf("PublishUpdate: %v", err)
	}

	deadline := time.Now().Add(5 * time.Second)
	for {
		disables, updates, _ := log.snapshot()
		if len(disables) >= 2 && len(updates) >= 1 {
			slices.Sort(disables)
			if want := []string{"key_rt@0", "key_rt@6"}; !slices.Equal(disables, want) {
				t.Errorf("disables = %v, want %v", disables, want)
			}
			if want := []string{"key_rt@7"}; !slices.Equal(updates, want) {
				t.Errorf("updates = %v, want %v", updates, want)
			}
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("notices received: disables %v, updates %v; want 2 disables and 1 update", disables, updates)
		}
		time.Sleep(20 * time.Millisecond)
	}
}
