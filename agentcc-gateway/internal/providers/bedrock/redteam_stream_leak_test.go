package bedrock

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"hash/crc32"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func buildTestEventStreamFrame(eventType string, payload []byte) []byte {
	// Minimal AWS EventStream binary frame: prelude (12B) + headers + payload + msgCRC (4B).
	var hdrs []byte
	writeHdr := func(name, val string) {
		hdrs = append(hdrs, byte(len(name)))
		hdrs = append(hdrs, name...)
		hdrs = append(hdrs, 7) // string type
		var l [2]byte
		binary.BigEndian.PutUint16(l[:], uint16(len(val)))
		hdrs = append(hdrs, l[:]...)
		hdrs = append(hdrs, val...)
	}
	writeHdr(":message-type", "event")
	writeHdr(":event-type", eventType)
	writeHdr(":content-type", "application/json")

	totalLen := uint32(12 + len(hdrs) + len(payload) + 4)
	hdrLen := uint32(len(hdrs))

	buf := make([]byte, 0, totalLen)
	var pre [8]byte
	binary.BigEndian.PutUint32(pre[0:4], totalLen)
	binary.BigEndian.PutUint32(pre[4:8], hdrLen)
	buf = append(buf, pre[:]...)
	var preCRC [4]byte
	binary.BigEndian.PutUint32(preCRC[:], crc32.ChecksumIEEE(pre[:]))
	buf = append(buf, preCRC[:]...)
	buf = append(buf, hdrs...)
	buf = append(buf, payload...)
	var msgCRC [4]byte
	binary.BigEndian.PutUint32(msgCRC[:], crc32.ChecksumIEEE(buf))
	buf = append(buf, msgCRC[:]...)
	return buf
}

func TestP1_3_BedrockInferenceProfileAbruptDisconnectZeroSlotLeak(t *testing.T) {
	// Stream 200 Converse chunks continuously (> 64-chunk channel buffer) to trigger
	// blocking on chunks <- chunk if ctx.Done() is not selected.
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
		w.WriteHeader(http.StatusOK)
		flusher, _ := w.(http.Flusher)

		deltaPayload, _ := json.Marshal(map[string]any{
			"contentBlockIndex": 0,
			"delta":             map[string]any{"text": "hello "},
		})
		frame := buildTestEventStreamFrame("contentBlockDelta", deltaPayload)

		for i := 0; i < 300; i++ {
			select {
			case <-r.Context().Done():
				return
			default:
			}
			if _, err := w.Write(frame); err != nil {
				return
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
	}))
	defer srv.Close()

	p, err := New("bedrock-test", config.ProviderConfig{
		BaseURL:            srv.URL,
		AWSAccessKeyID:     "test-bedrock-access-key",
		AWSSecretAccessKey: "test-bedrock-secret-key",
		AWSRegion:          "us-east-1",
		MaxConcurrent:      1, // Single slot: any leak permanently blocks next call!
		QueueTimeout:       2 * time.Second,
	})
	if err != nil {
		t.Fatalf("bedrock.New: %v", err)
	}
	defer p.Close()

	ctx, cancel := context.WithCancel(context.Background())
	req := &models.ChatCompletionRequest{
		// Inference profile ID routes through streamChatCompletionConverse forwarding loop.
		Model: "us.anthropic.claude-3-5-sonnet-20241022-v2:0",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"stream lots of tokens"`)},
		},
		Stream: true,
	}

	chunks, _ := p.StreamChatCompletion(ctx, req)

	// Read 1 chunk and abruptly disconnect WITHOUT draining remaining chunks!
	select {
	case _, ok := <-chunks:
		if !ok {
			t.Fatal("stream closed before first chunk")
		}
	case <-time.After(3 * time.Second):
		cancel()
		t.Fatal("timed out waiting for first chunk")
	}

	// Abrupt client TCP RST / cancel.
	cancel()

	// The single concurrency slot MUST be released promptly (proving forwarding goroutine exited).
	acqCtx, acqCancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer acqCancel()
	if err := p.acquireSemaphore(acqCtx); err != nil {
		t.Fatalf("P1-3 regression: semaphore slot leaked after abrupt Bedrock disconnect: %v", err)
	}
	p.releaseSemaphore(acqCtx)
}
