package server

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"testing/iotest"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// Keep the real provider POST and response body. Only the terminal read error
// is decorated, so all deadline variants can be exercised without timers.
type observedSpeechProvider struct {
	providers.Provider
	wrap func(context.Context, io.ReadCloser) io.ReadCloser
}

func (p observedSpeechProvider) CreateSpeech(ctx context.Context, req *models.SpeechRequest) (io.ReadCloser, string, error) {
	body, ct, err := p.Provider.(providers.SpeechProvider).CreateSpeech(ctx, req)
	if err != nil {
		return nil, "", err
	}
	return p.wrap(ctx, body), ct, nil
}

type observedSpeechBody struct {
	io.ReadCloser
	readError func(error) error
	closes    int
}

func (b *observedSpeechBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if err != nil && err != io.EOF {
		err = b.readError(err)
	}
	return n, err
}

func (b *observedSpeechBody) Close() error {
	b.closes++
	return b.ReadCloser.Close()
}

func TestCreateSpeechResponseBody(t *testing.T) {
	const path = "/v1/audio/speech"
	const audioMarker = "synthetic-audio-prefix"
	const audio = "RIFF\x00" + audioMarker + "\xff"
	const privateHost = "speech-read-marker.invalid"
	const privateURL = "https://" + privateHost + "/fixture"
	const dnsDetail = "synthetic stall"
	for _, tc := range []struct {
		name, typ, code, message string
		status                   int
		cause                    error
	}{
		{"complete", "", "", "", 200, nil},
		{"local-read-failure", models.ErrTypeInvalidRequest, "read_error", "Failed to read request body", 400, io.ErrUnexpectedEOF},
		{"truncated", models.ErrTypeUpstream, "provider_502", "failed to read speech response", 502, io.ErrUnexpectedEOF},
		{"other-read-failure", models.ErrTypeUpstream, "provider_502", "failed to read speech response", 502, io.ErrClosedPipe},
		{"context-deadline", models.ErrTypeGatewayTimeout, "gateway_timeout", "speech response read timed out", 504, context.DeadlineExceeded},
		{"os-deadline", models.ErrTypeGatewayTimeout, "gateway_timeout", "speech response read timed out", 504, os.ErrDeadlineExceeded},
		{"network-timeout", models.ErrTypeGatewayTimeout, "gateway_timeout", "speech response read timed out", 504, &net.DNSError{IsTimeout: true, Err: dnsDetail}},
		{"client-canceled", models.ErrTypeServer, "internal_error", "speech response read canceled", 500, context.Canceled},
		{"deadline-and-cancellation", models.ErrTypeServer, "internal_error", "speech response read canceled", 500, errors.Join(context.DeadlineExceeded, context.Canceled)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var posts atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost { // Ignore the registry's connectivity probe.
					http.NotFound(w, r)
					return
				}
				posts.Add(1)
				if r.URL.Path != path {
					t.Error("unexpected upstream POST path")
					http.NotFound(w, r)
					return
				}
				w.Header().Set("Content-Type", "audio/wav")
				if tc.cause != nil {
					w.Header().Set("Content-Length", strconv.Itoa(len(audio)+1))
				}
				io.WriteString(w, audio)
			}))
			defer up.Close()
			srv := createTestServer(t, up.URL)
			defer srv.asyncWorker.Stop()
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			var body *observedSpeechBody
			detail := "private-read-detail-" + tc.name
			provider, _ := srv.registry.GetProvider("openai")
			srv.registry.RegisterProvider("openai", &observedSpeechProvider{provider, func(callCtx context.Context, upstream io.ReadCloser) io.ReadCloser {
				body = &observedSpeechBody{ReadCloser: upstream, readError: func(err error) error {
					if !errors.Is(err, io.ErrUnexpectedEOF) || callCtx.Err() != nil || tc.cause == nil {
						t.Errorf("expected a truncated 200 body with a live provider context, got %v (%v)", err, callCtx.Err())
						return err
					}
					if tc.cause == context.Canceled {
						cancel() // The caller disconnects after the provider has returned headers.
					}
					return fmt.Errorf("%s at %s: %w", detail, privateURL, tc.cause)
				}}
				return body
			}}, []string{"tts-1"})

			logs := &safeBuffer{}
			old, out, flags, prefix := slog.Default(), log.Writer(), log.Flags(), log.Prefix()
			slog.SetDefault(slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
			defer func() {
				slog.SetDefault(old)
				log.SetOutput(out)
				log.SetFlags(flags)
				log.SetPrefix(prefix)
			}()
			r := httptest.NewRequestWithContext(ctx, http.MethodPost, path, strings.NewReader(`{"model":"tts-1","input":"fixture","voice":"alloy"}`))
			r.Header.Set("Content-Type", "application/json")
			wantPosts := int32(1)
			if tc.status == http.StatusBadRequest {
				r.Body = io.NopCloser(iotest.ErrReader(tc.cause)) // Same read error, but before dispatch.
				wantPosts = 0
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, r)

			if n := posts.Load(); n != wantPosts {
				t.Fatalf("upstream speech POSTs = %d, want %d", n, wantPosts)
			}
			if wantPosts != 0 && (body == nil || body.closes != 1) {
				t.Fatal("gateway must close the upstream body exactly once")
			}
			result := w.Result()
			defer result.Body.Close()
			if result.StatusCode != tc.status {
				t.Errorf("status = %d, want %d", result.StatusCode, tc.status)
			}

			response, capturedLogs := w.Body.String(), logs.String()
			for _, marker := range []string{detail, privateHost, dnsDetail, audioMarker, base64.StdEncoding.EncodeToString([]byte(audio))} {
				if strings.Contains(capturedLogs, marker) {
					t.Error("upstream read details or audio escaped into the logs")
				}
				if tc.cause != nil && strings.Contains(response, marker) {
					t.Error("upstream read details or audio escaped into the error response")
				}
			}
			if tc.cause == nil {
				if response != audio || result.Header.Get("Content-Type") != "audio/wav" {
					t.Error("successful speech did not preserve the bytes and upstream content type")
				}
				return
			}
			if result.Header.Get("Content-Type") != "application/json" || len(result.Header.Values("Retry-After")) != 0 {
				t.Error("want a JSON error without Retry-After")
			}
			var got map[string]any
			if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
				t.Fatalf("invalid error envelope: %v", err)
			}
			want := map[string]any{"error": map[string]any{
				"message": tc.message, "type": tc.typ, "param": nil, "code": tc.code,
			}}
			if tc.typ == models.ErrTypeUpstream {
				// A failure the gateway made for the provider names the provider,
				// with only the fixed message as provider_message.
				envelope := want["error"].(map[string]any)
				envelope["message"] = `Provider "openai" failed: ` + tc.message
				envelope["metadata"] = map[string]any{
					"provider": "openai", "provider_status": float64(0), "provider_message": tc.message,
				}
			}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("response did not match the complete fixed %s/%s error envelope", tc.typ, tc.code)
			}
		})
	}
}
