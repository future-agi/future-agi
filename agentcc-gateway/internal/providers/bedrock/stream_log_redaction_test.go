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

// encodeEventStreamMessage frames one AWS event stream message with string
// headers, as readEventStreamMessage reads it.
func encodeEventStreamMessage(headers map[string]string, payload []byte) []byte {
	var hdr bytes.Buffer
	for name, value := range headers {
		hdr.WriteByte(byte(len(name)))
		hdr.WriteString(name)
		hdr.WriteByte(7) // string
		var n [2]byte
		binary.BigEndian.PutUint16(n[:], uint16(len(value)))
		hdr.Write(n[:])
		hdr.WriteString(value)
	}

	var out bytes.Buffer
	prelude := make([]byte, 8)
	binary.BigEndian.PutUint32(prelude[0:4], uint32(8+4+hdr.Len()+len(payload)+4))
	binary.BigEndian.PutUint32(prelude[4:8], uint32(hdr.Len()))
	out.Write(prelude)
	var crc [4]byte
	binary.BigEndian.PutUint32(crc[:], crc32.ChecksumIEEE(prelude))
	out.Write(crc[:])
	out.Write(hdr.Bytes())
	out.Write(payload)
	binary.BigEndian.PutUint32(crc[:], crc32.ChecksumIEEE(out.Bytes()))
	out.Write(crc[:])
	return out.Bytes()
}

type bedrockLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *bedrockLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *bedrockLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// A stream exception's text can quote a credential back. The provider's log
// line for it keeps the diagnosis without one.
func TestStreamExceptionLogOmitsCredential(t *testing.T) {
	configKey := "bedrock-config-credential-" + strings.Repeat("9", 16)
	shapedKey := "sk-proj-" + strings.Repeat("Tg2", 12)
	models.AddConfigSecrets(configKey)

	logs := &bedrockLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	payload, _ := json.Marshal(map[string]string{"message": "invalid key " + configKey + " or " + shapedKey})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
		w.WriteHeader(http.StatusOK)
		w.Write(encodeEventStreamMessage(map[string]string{
			":message-type":   "exception",
			":exception-type": "validationException",
		}, payload))
	}))
	defer server.Close()

	p := newTestProvider(t, server.URL)
	defer p.Close()

	chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "anthropic.claude-3-sonnet-20240229-v1:0",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Hello"`)}},
	})
	for range chunks {
	}
	var streamErr error
	for err := range errs {
		streamErr = err
	}
	if streamErr == nil {
		t.Fatal("the stream exception was not reported")
	}

	out := logs.String()
	if !strings.Contains(out, "error parsing stream event") {
		t.Fatalf("no stream event log line")
	}
	if strings.Contains(out, configKey) {
		t.Error("the configured credential reached the log")
	}
	if strings.Contains(out, shapedKey) {
		t.Error("the key-shaped token reached the log")
	}
	if !strings.Contains(out, "invalid key") {
		t.Error("the log line lost its diagnosis")
	}
}

func TestStreamExceptionLogOmitsRequestAndProviderSecrets(t *testing.T) {
	orgKey := "bedrock-org-unshaped-secret-" + strings.Repeat("6", 16)
	awsSecret := "bedrock-aws-unshaped-secret-" + strings.Repeat("7", 16)

	logs := &bedrockLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	payload, _ := json.Marshal(map[string]string{
		"message": "upstream rejected " + orgKey + " and " + awsSecret,
	})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
		w.WriteHeader(http.StatusOK)
		w.Write(encodeEventStreamMessage(map[string]string{
			":message-type":   "exception",
			":exception-type": "validationException",
		}, payload))
	}))
	defer server.Close()

	p := newTestProvider(t, server.URL)
	p.credentials.SecretAccessKey = awsSecret
	defer p.Close()

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.AddLogSecrets(orgKey)
	ctx := models.WithRequestContext(context.Background(), rc)

	chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
		Model:    "anthropic.claude-3-sonnet-20240229-v1:0",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Hello"`)}},
	})
	for range chunks {
	}
	for range errs {
	}

	out := logs.String()
	if !strings.Contains(out, "error parsing stream event") {
		t.Fatal("no stream event log line")
	}
	if strings.Contains(out, orgKey) {
		t.Error("request org secret reached bedrock stream log")
	}
	if strings.Contains(out, awsSecret) {
		t.Error("bedrock provider secret reached stream log")
	}
	if !strings.Contains(out, "upstream rejected") {
		t.Error("bedrock stream log lost diagnosis")
	}
}
