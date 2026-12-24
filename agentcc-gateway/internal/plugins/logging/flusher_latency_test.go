package logging

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// firstPost ends the measured part of a flush: it calls sent for the first
// webhook call, before anything is written, and refuses it.
type firstPost struct{ sent func() }

func (p firstPost) RoundTrip(*http.Request) (*http.Response, error) {
	p.sent()
	return nil, errors.New("no webhook in this test")
}

// pingPong bounces one byte over a loopback connection until the test ends,
// and returns the count of round trips. It stands for a request: it needs the
// network again and again, and hardly any CPU.
func pingPong(t *testing.T) *atomic.Int64 {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	client, err := net.Dial("tcp", ln.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	server, err := ln.Accept()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { client.Close(); server.Close(); ln.Close() })
	go io.Copy(server, server)
	var trips atomic.Int64
	go func() {
		b := []byte{0}
		for {
			if _, err := client.Write(b); err != nil {
				return
			}
			if _, err := io.ReadFull(client, b); err != nil {
				return
			}
			trips.Add(1)
		}
	}()
	return &trips
}

// On one CPU, network traffic must go on while a flush encodes its records.
// Without rests the runtime looks at the network about every 10 ms, which is
// at most one round trip in 10 ms. With them there are many in each
// millisecond. The limit, one in 2 ms, is far from both, and it does not
// depend on how fast the machine encodes.
func TestLogFlusher_NetworkGoesOnWhileAFlushEncodes(t *testing.T) {
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(1))
	trips := pingPong(t)

	f := NewLogFlusher("http://webhook.invalid", "", time.Hour, 5000)
	var tripsAtPost int64
	var posted time.Time
	f.client = &http.Client{Transport: firstPost{sent: func() {
		if posted.IsZero() {
			tripsAtPost, posted = trips.Load(), time.Now()
		}
	}}}
	prompt := json.RawMessage(`"` + strings.Repeat("p", 2000) + `"`)
	for i := range 900 { // one batch, by count and by size
		f.Enqueue(TraceRecord{
			RequestID:   fmt.Sprintf("req-%d", i),
			RequestBody: &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: prompt}}},
		})
	}

	before, start := trips.Load(), time.Now()
	f.flush()
	if posted.IsZero() {
		t.Fatal("the flush sent nothing")
	}
	got, took := tripsAtPost-before, posted.Sub(start)
	t.Logf("%d round trips in the %v the flush took to encode", got, took)
	if want := int64(took / (2 * time.Millisecond)); got < want {
		t.Errorf("%d round trips while the flush encoded for %v, want at least %d", got, took, want)
	}
}
