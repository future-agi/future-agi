package bedrock

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"hash/crc32"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type lockedLogBuf struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedLogBuf) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedLogBuf) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func encodeEventStreamException(payload []byte) []byte {
	var hdr bytes.Buffer
	writeStrHeader := func(name, val string) {
		hdr.WriteByte(byte(len(name)))
		hdr.WriteString(name)
		hdr.WriteByte(7) // string header type
		_ = binary.Write(&hdr, binary.BigEndian, uint16(len(val)))
		hdr.WriteString(val)
	}
	writeStrHeader(":message-type", "exception")
	writeStrHeader(":exception-type", "throttlingException")

	headersBytes := hdr.Bytes()
	totalLen := uint32(8 + 4 + len(headersBytes) + len(payload) + 4)

	var frame bytes.Buffer
	_ = binary.Write(&frame, binary.BigEndian, totalLen)
	_ = binary.Write(&frame, binary.BigEndian, uint32(len(headersBytes)))
	preludeCRC := crc32.ChecksumIEEE(frame.Bytes())
	_ = binary.Write(&frame, binary.BigEndian, preludeCRC)
	frame.Write(headersBytes)
	frame.Write(payload)
	msgCRC := crc32.ChecksumIEEE(frame.Bytes())
	_ = binary.Write(&frame, binary.BigEndian, msgCRC)
	return frame.Bytes()
}

func TestBedrockStreamExceptionsRedactCredentialsAndKeepCode(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917BR"
		bearer = "SYNTHBEARER917BR"
		skKey  = "sk-proj-SYNTHBR9170001"
	)

	payload, err := json.Marshal(map[string]any{
		"code":    "insufficient_quota",
		"message": "failed calling https://" + host + "/model/invoke?alt=sse&key=" + urlKey + " with Authorization: Bearer " + bearer + " and " + skKey,
	})
	if err != nil {
		t.Fatal(err)
	}
	frame := encodeEventStreamException(payload)

	checkClean := func(t *testing.T, label, text string) {
		t.Helper()
		for _, secret := range []string{urlKey, bearer, skKey} {
			if strings.Contains(text, secret) {
				t.Errorf("%s leaked %q: %q", label, secret, text)
			}
		}
		if !strings.Contains(text, "insufficient_quota") {
			t.Errorf("%s lost error code insufficient_quota: %q", label, text)
		}
		if !strings.Contains(text, host) {
			t.Errorf("%s lost diagnostic host %q: %q", label, host, text)
		}
		if strings.Contains(text, "REDACTEDREDACTED") {
			t.Errorf("%s contains repeated placeholder: %q", label, text)
		}
	}

	t.Run("invoke_stream_exception", func(t *testing.T) {
		logs := &lockedLogBuf{}
		prev := slog.Default()
		slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
		t.Cleanup(func() { slog.SetDefault(prev) })

		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(frame)
		}))
		defer srv.Close()

		p := newTestProvider(t, srv.URL)
		defer p.Close()

		chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "anthropic.claude-3-sonnet-20240229-v1:0",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		for range chunks {
		}
		streamErr := <-errs
		if streamErr == nil {
			t.Fatal("expected stream exception error")
		}
		checkClean(t, "returned error", streamErr.Error())
		checkClean(t, "logged warning", logs.String())
	})

	t.Run("converse_stream_exception", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(frame)
		}))
		defer srv.Close()

		p := newTestProvider(t, srv.URL)
		defer p.Close()

		chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "us.anthropic.claude-3-5-sonnet-20240620-v1:0",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		for range chunks {
		}
		streamErr := <-errs
		if streamErr == nil {
			t.Fatal("expected converse stream exception error")
		}
		checkClean(t, "converse error", streamErr.Error())
	})
}
