package batch_test

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"os/exec"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// ownRedis is a Redis that no other test uses.
func ownRedis(t *testing.T) *redisstate.Client {
	t.Helper()
	binary, err := exec.LookPath("redis-server")
	if err != nil {
		t.Skip("no redis-server: the test needs a Redis of its own to fill")
	}
	free, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := free.Addr().String()
	_ = free.Close()
	server := exec.Command(binary, "--bind", "127.0.0.1", "--port", addr[strings.LastIndex(addr, ":")+1:], "--save", "", "--maxmemory-policy", "noeviction")
	if err := server.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = server.Process.Kill(); _ = server.Wait() })
	for deadline := time.Now().Add(20 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		client, err := redisstate.NewClient(redisstate.Config{Address: addr})
		if err == nil {
			t.Cleanup(func() { _ = client.Close() })
			return client
		}
		if time.Now().After(deadline) {
			t.Fatal(err)
		}
	}
}

// Redis is at its memory cap for longer than a result is offered. That is no refusal of
// these results: once there is room, each answer is stored.
func TestAFullRedisCostsNoAnswer(t *testing.T) {
	client := ownRedis(t)
	limit := func(bytes string) {
		if err := client.Redis().ConfigSet(t.Context(), "maxmemory", bytes).Err(); err != nil {
			t.Fatal(err)
		}
	}
	began := time.Now()
	var passed atomic.Int64
	ticks := make(chan time.Time)
	run := make(chan struct{})
	const lease = time.Hour
	p := batch.NewProcessor(func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		<-run
		return &models.ChatCompletionResponse{ID: strings.Repeat("a", 1000)}, nil, nil
	}, batch.WithSharedStore(redisstate.NewBatchStore(client, "test:full:"), "a"), batch.WithOwnerLease(lease, time.Second),
		batch.WithTestClock(func() time.Time { return began.Add(time.Duration(passed.Load())) }, ticks))
	t.Cleanup(p.Stop)
	b, err := p.SubmitFor(make([]*models.ChatCompletionRequest, 3), 3, "", batch.Caller{OrgID: "alpha"})
	if err != nil {
		t.Fatal(err)
	}
	limit("1")
	close(run)
	tick := func() {
		passed.Add(int64(time.Second))
		select {
		case ticks <- time.Time{}:
		case <-time.After(20 * time.Second):
			t.Fatal("the owner takes no renewal")
		}
	}
	for time.Duration(passed.Load()) < batch.UnstoredLimit+time.Minute {
		tick()
	}
	if _, held := p.Get(b.ID); !held {
		t.Fatal("the batch has ended with a full Redis")
	}
	limit("0")
	for deadline := time.Now().Add(20 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		select {
		case ticks <- time.Time{}:
		default: // the owner writes, or it has ended with the write that was under way
		}
		read, err := p.GetFor(b.ID, "alpha")
		if err == nil && read.GetStatus() == "completed" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("with room again the batch reads %v, %v", read, err)
		}
	}
	read, err := p.GetFor(b.ID, "alpha")
	if err != nil {
		t.Fatal(err)
	}
	if _, summary, err := read.EachResult(t.Context(), func(text []byte) error {
		var r batch.Result
		if err := json.Unmarshal(text, &r); err != nil || r.Status != "success" {
			return fmt.Errorf("item %d reads %s %q, %v", r.Index, r.Status, r.Error, err)
		}
		return nil
	}); err != nil || summary.Completed != 3 {
		t.Errorf("%+v, %v", summary, err)
	}
}
