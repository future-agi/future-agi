package providers

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"hash/crc32"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// resetConn is a connection whose other side resets it where it would have closed it.
type resetConn struct{ net.Conn }

func (c resetConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	if err == io.EOF {
		err = syscall.ECONNRESET
	}
	return n, err
}

// awsEvent is one message of an AWS event stream.
func awsEvent(kind, payload string) string {
	var headers []byte
	for _, header := range [][2]string{{":message-type", "event"}, {":event-type", kind}} {
		headers = append(headers, byte(len(header[0])))
		headers = append(headers, header[0]...)
		headers = append(headers, 7) // a string
		headers = binary.BigEndian.AppendUint16(headers, uint16(len(header[1])))
		headers = append(headers, header[1]...)
	}
	message := binary.BigEndian.AppendUint32(nil, uint32(16+len(headers)+len(payload)))
	message = binary.BigEndian.AppendUint32(message, uint32(len(headers)))
	message = binary.BigEndian.AppendUint32(message, crc32.ChecksumIEEE(message))
	message = append(message, headers...)
	message = append(message, payload...)
	return string(binary.BigEndian.AppendUint32(message, crc32.ChecksumIEEE(message)))
}

// A finish_reason completes a streamed answer, also when its connection breaks before the
// event that closes the stream. Without one, an answer that breaks off is an error, and so
// is a stream that stays open until its time is over. Servers in OpenAI's format may close
// their stream in good order without a finish_reason: that answer is whole.
func TestAFailedReadBreaksOnlyAnUnfinishedStream(t *testing.T) {
	const chatText = `data: {"id":"c","choices":[{"index":0,"delta":{"content":"half"}}]}` + "\n\n"
	const chatFinish = `data: {"id":"c","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}` + "\n\n"
	const claudeText = `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"half"}}`
	const claudeFinish = `{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}`
	adapters := map[string]struct {
		open                func(config.ProviderConfig) (Provider, error)
		model, text, finish string
	}{
		"openai": {
			func(cfg config.ProviderConfig) (Provider, error) { return openai.New("p", cfg) },
			"some-model", chatText, chatFinish,
		},
		"azure": {
			func(cfg config.ProviderConfig) (Provider, error) { return azure.New("p", cfg) },
			"some-model", chatText, chatFinish,
		},
		"anthropic": {
			func(cfg config.ProviderConfig) (Provider, error) { return anthropic.New("p", cfg) },
			"some-model", "data: " + claudeText + "\n\n", "data: " + claudeFinish + "\n\n",
		},
		"bedrock": {
			func(cfg config.ProviderConfig) (Provider, error) { return bedrock.New("p", cfg) },
			"anthropic.claude-x", awsEvent("chunk", claudeText), awsEvent("chunk", claudeFinish),
		},
		"bedrock converse": {
			func(cfg config.ProviderConfig) (Provider, error) { return bedrock.New("p", cfg) },
			"us.anthropic.claude-x",
			awsEvent("contentBlockDelta", `{"contentBlockIndex":0,"delta":{"text":"half"}}`),
			awsEvent("messageStop", `{"stopReason":"end_turn"}`),
		},
	}
	const (
		closes = "the stream closes"
		resets = "the connection is reset"
		silent = "nothing more comes"
		leaves = "the caller leaves"
	)
	for name, adapter := range adapters {
		for _, tc := range []struct {
			name     string
			finished bool
			end      string
			status   int
			message  string
		}{
			{"a reset after the finish", true, resets, 0, ""},
			{"a close after the finish", true, closes, 0, ""},
			{"silence after the finish", true, silent, http.StatusGatewayTimeout, "timed out"},
			{"a reset before the finish", false, resets, http.StatusBadGateway, "connection reset"},
			{"a close before the finish", false, closes, http.StatusBadGateway, "ended before completing"},
			{"the caller leaves", false, leaves, 0, ""},
		} {
			if tc.end == closes && !tc.finished && (name == "openai" || name == "azure") {
				tc.status, tc.message = 0, ""
			}
			t.Run(name+"/"+tc.name, func(t *testing.T) {
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					w.Header().Set("Content-Type", r.Header.Get("Accept"))
					_, _ = io.WriteString(w, adapter.text)
					if tc.finished {
						_, _ = io.WriteString(w, adapter.finish)
					}
					w.(http.Flusher).Flush()
					switch tc.end {
					case resets:
						panic(http.ErrAbortHandler)
					case silent, leaves:
						<-r.Context().Done()
					}
				}))
				defer upstream.Close()
				cfg := config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key", DefaultTimeout: 10 * time.Second}
				if strings.HasPrefix(name, "bedrock") {
					cfg.APIKey, cfg.AWSRegion, cfg.AWSAccessKeyID, cfg.AWSSecretAccessKey = "", "us-east-1", "SYNTHETIC", "synthetic"
				}
				if tc.end == silent {
					cfg.DefaultTimeout = 300 * time.Millisecond
				}
				if tc.end == resets {
					cfg.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
						conn, err := new(net.Dialer).DialContext(ctx, network, addr)
						if err != nil {
							return nil, err
						}
						return resetConn{conn}, nil
					}
				}
				p, err := adapter.open(cfg)
				if err != nil {
					t.Fatal(err)
				}
				defer p.Close()

				ctx, leave := context.WithCancel(t.Context())
				defer leave()
				chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
					Model:    adapter.model,
					Stream:   true,
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				})
				text, finish := "", ""
				for chunk := range chunks {
					for _, choice := range chunk.Choices {
						if choice.Delta.Content != nil {
							text += *choice.Delta.Content
						}
						if choice.FinishReason != nil {
							finish += *choice.FinishReason
						}
					}
					if tc.end == leaves {
						leave()
					}
				}
				err = <-errs
				if text != "half" || (finish == "stop") != tc.finished {
					t.Errorf("got the text %q and the finish_reason %q, want all that was sent", text, finish)
				}
				if tc.status == 0 {
					if err != nil {
						t.Errorf("error = %v, want none", err)
					}
					return
				}
				var apiErr *models.APIError
				if !errors.As(err, &apiErr) || apiErr.Status != tc.status || !strings.Contains(apiErr.Message, tc.message) {
					t.Errorf("error = %v, want a %d with %q", err, tc.status, tc.message)
				}
			})
		}
	}
}
