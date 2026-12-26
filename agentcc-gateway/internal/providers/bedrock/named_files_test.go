package bedrock

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/room"
)

// The translation of a request whose files need no room.

func translateRequest(req *models.ChatCompletionRequest) (*bedrockRequest, string) {
	return newNamedFiles(context.Background()).translateRequest(req)
}

func translateMessage(msg models.Message) bedrockMessage {
	return newNamedFiles(context.Background()).translateMessage(msg)
}

func translateVisionContent(content json.RawMessage) []bedrockContentBlock {
	blocks, _ := newNamedFiles(context.Background()).mediaBlocks(content)
	return blocks
}

func convertImageToBedrock(imageURL string) *bedrockContentBlock {
	return newNamedFiles(context.Background()).convertImageToBedrock(imageURL)
}

// serveFiles answers each download with body.
func serveFiles(t *testing.T, body func(*http.Request) io.ReadCloser) {
	t.Helper()
	original := sharedDownloadClient
	t.Cleanup(func() { sharedDownloadClient = original })
	sharedDownloadClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		if err := req.Context().Err(); err != nil {
			return nil, err
		}
		return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"image/png"}}, Body: body(req), Request: req}, nil
	})}
}

// useRoom gives the files of the test a room of their own.
func useRoom(t *testing.T, r *room.Room) {
	t.Helper()
	original := namedFilesRoom
	t.Cleanup(func() { namedFilesRoom = original })
	namedFilesRoom = func() *room.Room { return r }
}

type zeros struct{ read *atomic.Int64 }

func (z zeros) Read(p []byte) (int, error) {
	clear(p)
	z.read.Add(int64(len(p)))
	return len(p), nil
}

func requestWithFiles(n int, kind string) *models.ChatCompletionRequest {
	part := `{"type":"image_url","image_url":{"url":"https://files.example/a.png"}}`
	if kind == "file" {
		part = `{"type":"file","file":{"file_id":"https://files.example/a.png"}}`
	}
	return &models.ChatCompletionRequest{
		Model:    "anthropic.claude-sonnet-4-20250514-v1:0",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage("[" + strings.Repeat(part+",", n-1) + part + "]")}},
	}
}

func bedrockAt(t *testing.T, handler http.HandlerFunc) *Provider {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	p, err := New("bedrock", config.ProviderConfig{BaseURL: srv.URL, AWSRegion: "us-east-1", AWSAccessKeyID: "a", AWSSecretAccessKey: "b"})
	if err != nil {
		t.Fatal(err)
	}
	return p
}

func chatError(p *Provider, ctx context.Context, req *models.ChatCompletionRequest, stream bool) error {
	if !stream {
		_, err := p.ChatCompletion(ctx, req)
		return err
	}
	chunks, errs := p.StreamChatCompletion(ctx, req)
	for range chunks {
	}
	return <-errs
}

// The files of a request count together, and Bedrock does not see one that has too many.
func TestNamedFilesHaveOneLimitTogether(t *testing.T) {
	const size = maxNamedFilesBytes / 4 * 3 / 5 // of a file: five are the most
	for _, tc := range []struct {
		name  string
		files int
		each  int64
		want  int
	}{
		{"the most that Bedrock takes", 5, size, http.StatusOK},
		{"one file more", 6, size, http.StatusRequestEntityTooLarge},
		{"one large file", 1, 21 << 20, http.StatusRequestEntityTooLarge},
	} {
		for kind, stream := range map[string]bool{"image": false, "file": true} {
			t.Run(fmt.Sprintf("%s/%s/stream=%v", tc.name, kind, stream), func(t *testing.T) {
				var read, calls atomic.Int64
				serveFiles(t, func(*http.Request) io.ReadCloser {
					return io.NopCloser(io.LimitReader(zeros{&read}, tc.each))
				})
				p := bedrockAt(t, func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					_, _ = io.Copy(io.Discard, r.Body)
					if !stream {
						_, _ = io.WriteString(w, `{"content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":1,"output_tokens":1}}`)
					}
				})
				err := chatError(p, t.Context(), requestWithFiles(tc.files, kind), stream)
				if tc.want == http.StatusOK {
					if err != nil || calls.Load() != 1 {
						t.Fatalf("error %v after %d calls, want an answer", err, calls.Load())
					}
					return
				}
				var refused *models.APIError
				if !errors.As(err, &refused) || refused.Status != tc.want || refused.Code != "request_too_large" {
					t.Errorf("error %v, want %d request_too_large", err, tc.want)
				}
				if calls.Load() != 0 {
					t.Error("Bedrock was called")
				}
				if most := int64(maxNamedFilesBytes/4*3 + 64<<10); read.Load() > most {
					t.Errorf("%d bytes were loaded, want at most %d", read.Load(), most)
				}
			})
		}
	}
}

func TestNamedFileIsSentWhole(t *testing.T) {
	for _, size := range []int{0, 1, 2, 3, 32<<10 - 1, 32 << 10, 32<<10 + 1, 1 << 20} {
		file := make([]byte, size)
		for i := range file {
			file[i] = byte(i * 7)
		}
		serveFiles(t, func(*http.Request) io.ReadCloser { return io.NopCloser(strings.NewReader(string(file))) })
		mediaType, data, err := newNamedFiles(t.Context()).load("https://files.example/a")
		if err != nil || mediaType != "image/png" || data != base64.StdEncoding.EncodeToString(file) {
			t.Errorf("size %d: %q, %d characters, error %v", size, mediaType, len(data), err)
		}
	}
}

// hanging gives no byte until ctx ends.
type hanging struct{ ctx context.Context }

func (h hanging) Read([]byte) (int, error) { <-h.ctx.Done(); return 0, h.ctx.Err() }

func TestADownloadEndsWithItsCall(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		downloads := 0
		serveFiles(t, func(req *http.Request) io.ReadCloser {
			downloads++
			return io.NopCloser(hanging{req.Context()})
		})
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		start := time.Now()
		files := newNamedFiles(ctx)
		defer files.close()
		files.translateRequest(requestWithFiles(9, "image"))
		var ended *models.APIError
		if !errors.As(files.err, &ended) || ended.Status != http.StatusGatewayTimeout {
			t.Errorf("error %v, want a gateway timeout", files.err)
		}
		if took := time.Since(start); took != time.Second || downloads != 1 {
			t.Errorf("%d downloads ended after %v, want one after the time of the call", downloads, took)
		}
	})
}

// A server ends a download that waits too long. The file is not left out for that.
func TestAFileIsLoadedAgainWhenItsDownloadBrokeInTheLine(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := room.New(100*memoryOfNamedFiles, 100*memoryOfNamedFiles)
		useRoom(t, r)
		other := r.Share("other")
		if _, err := other.Take(t.Context(), 1); err != nil {
			t.Fatal(err)
		}
		downloads := 0
		serveFiles(t, func(*http.Request) io.ReadCloser {
			if downloads++; downloads == 1 {
				return io.NopCloser(io.MultiReader(strings.NewReader("half"), brokenReader{}))
			}
			return io.NopCloser(strings.NewReader("half and half"))
		})
		time.AfterFunc(time.Minute, other.Close)
		files := newNamedFiles(t.Context())
		defer files.close()
		_, data, err := files.load("https://files.example/a")
		if want := base64.StdEncoding.EncodeToString([]byte("half and half")); err != nil || data != want {
			t.Errorf("load = %q, %v; want the whole file", data, err)
		}
		if downloads != 2 {
			t.Errorf("%d downloads, want 2", downloads)
		}
	})
}

type brokenReader struct{}

func (brokenReader) Read([]byte) (int, error) { return 0, io.ErrUnexpectedEOF }

// A file that cannot be loaded is left out after one try, and the call goes on.
func TestAFileThatCannotBeLoadedIsLeftOut(t *testing.T) {
	downloads := 0
	serveFiles(t, func(*http.Request) io.ReadCloser { downloads++; return io.NopCloser(brokenReader{}) })
	files := newNamedFiles(t.Context())
	defer files.close()
	br, _ := files.translateRequest(requestWithFiles(1, "image"))
	if files.err != nil || downloads != 1 || len(br.leftOut) != 1 {
		t.Errorf("error %v, %d downloads, left out %v; want one image left out after one try", files.err, downloads, br.leftOut)
	}
}

// While Bedrock works, a call holds its files once. After it, it holds nothing.
func TestTheRoomOfFilesIsGivenBack(t *testing.T) {
	const text = 40_000 // base64 of 30,000 bytes
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			r := room.New(text*memoryOfNamedFiles, text*memoryOfNamedFiles)
			useRoom(t, r)
			var read atomic.Int64
			serveFiles(t, func(*http.Request) io.ReadCloser { return io.NopCloser(io.LimitReader(zeros{&read}, 30_000)) })
			free := func(n int64) bool {
				ctx, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
				defer cancel()
				s := r.Share("other")
				defer s.Close()
				_, err := s.Take(ctx, n)
				return err == nil
			}
			var less, more bool
			p := bedrockAt(t, func(w http.ResponseWriter, _ *http.Request) {
				less, more = free(text*(memoryOfNamedFiles-1)), free(text*(memoryOfNamedFiles-1)+1)
				w.WriteHeader(http.StatusBadRequest)
			})
			if err := chatError(p, t.Context(), requestWithFiles(1, "image"), stream); err == nil {
				t.Fatal("no error of Bedrock")
			}
			if !less || more {
				t.Errorf("while Bedrock works: free without the files %v, and one byte more %v; want true and false", less, more)
			}
			if !free(text * memoryOfNamedFiles) {
				t.Error("the call holds room after its end")
			}
		})
	}
}
