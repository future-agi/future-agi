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
	"net/http/httptrace"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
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

// useRooms gives the files of the test rooms of their own, in bytes of text.
func useRooms(t *testing.T, small, any int64) (*room.Room, *room.Room) {
	t.Helper()
	original := namedFilesRooms
	t.Cleanup(func() { namedFilesRooms = original })
	rooms := struct{ small, any *room.Room }{room.New(small*memoryOfNamedFiles, 0), room.New(any*memoryOfNamedFiles, 0)}
	namedFilesRooms = func() struct{ small, any *room.Room } { return rooms }
	return rooms.small, rooms.any
}

// fill takes n bytes of text of the room.
func fill(t *testing.T, r *room.Room, n int64) *room.Share {
	t.Helper()
	s := r.Share("other")
	if !s.Grow(n * memoryOfNamedFiles) {
		t.Fatal("the room is not empty")
	}
	return s
}

// free reports whether the room has n bytes of memory.
func free(r *room.Room, n int64) bool {
	s := r.Share("other")
	defer s.Close()
	return s.Grow(n)
}

// serveFilesOf answers each download with n bytes of a reader. known says whether the
// answer has their number.
func serveFilesOf(t *testing.T, known bool, file func() (int64, io.Reader)) {
	t.Helper()
	serveFiles(t, nil)
	sharedDownloadClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		n, r := file()
		resp := &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"image/png"}},
			Body: io.NopCloser(io.LimitReader(r, n)), ContentLength: -1, Request: req}
		if known {
			resp.ContentLength = n
		}
		return resp, nil
	})}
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
		_, err := newInvokeBody(ctx, requestWithFiles(9, "image"))
		checkEndedBeforeCall(t, err)
		if took := time.Since(start); took != time.Second || downloads != 1 {
			t.Errorf("%d downloads ended after %v, want one after the time of the call", downloads, took)
		}
	})
}

func checkEndedBeforeCall(t *testing.T, err error) {
	t.Helper()
	var ended *models.APIError
	if !errors.As(err, &ended) || ended.Status != http.StatusRequestTimeout || !models.NotSent(err) {
		t.Errorf("error %v, want a timeout from before the call", err)
	}
}

// What watches the call's own request does not see a download as one.
func TestADownloadIsNotTheCall(t *testing.T) {
	seen := false
	serveFiles(t, func(req *http.Request) io.ReadCloser {
		seen = seen || httptrace.ContextClientTrace(req.Context()) != nil
		return io.NopCloser(strings.NewReader("a"))
	})
	ctx := httptrace.WithClientTrace(t.Context(), &httptrace.ClientTrace{})
	body, err := newInvokeBody(ctx, requestWithFiles(1, "image"))
	if err != nil {
		t.Fatal(err)
	}
	if body.close(); seen {
		t.Error("the download carries the trace of the call")
	}
}

// A request whose files do not fit holds nothing while it waits. Then it loads all of
// them again, and none is left out.
func TestARequestWaitsForTheRoomOfItsFiles(t *testing.T) {
	const small, large = 400, smallNamedFilesBytes + 400 // of base64 text
	for _, tc := range []struct {
		name  string
		text  int64
		known bool // the server says how long the file is
	}{{"small, known", small, true}, {"small, unknown", small, false}, {"large, known", large, true}, {"large, unknown", large, false}} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				smallRoom, anyRoom := useRooms(t, smallNamedFilesBytes, maxNamedFilesBytes)
				// The first of the two files fits.
				first := map[int64]int64{large: large}[tc.text]
				otherSmall, otherLarge := fill(t, smallRoom, smallNamedFilesBytes-small), fill(t, anyRoom, maxNamedFilesBytes-first)
				var read atomic.Int64
				downloads := 0
				serveFilesOf(t, tc.known, func() (int64, io.Reader) {
					downloads++
					return tc.text / 4 * 3, zeros{&read}
				})
				nothing := false
				time.AfterFunc(time.Minute, func() {
					nothing = otherSmall.Grow(smallNamedFilesBytes*memoryOfNamedFiles) && otherLarge.Grow(maxNamedFilesBytes*memoryOfNamedFiles)
					otherSmall.Close()
					otherLarge.Close()
				})
				start := time.Now()
				body, err := newInvokeBody(t.Context(), requestWithFiles(2, "image"))
				if err != nil {
					t.Fatal(err)
				}
				defer body.close()
				if time.Since(start) != time.Minute || !nothing {
					t.Errorf("the request waited %v, and held nothing meanwhile: %v", time.Since(start), nothing)
				}
				if got := strings.Count(string(body.data), strings.Repeat("A", int(tc.text))); got != 2 {
					t.Errorf("the request has %d of its 2 files", got)
				}
				if downloads != 4 {
					t.Errorf("%d downloads, want each file twice", downloads)
				}
			})
		})
	}
}

// Calls that waited load at the same time, as many as fit.
func TestCallsThatWaitedLoadTogether(t *testing.T) {
	for _, known := range []bool{true, false} {
		t.Run(fmt.Sprintf("known=%v", known), func(t *testing.T) { waitTogether(t, known) })
	}
}

func waitTogether(t *testing.T, known bool) {
	synctest.Test(t, func(t *testing.T) {
		const text, calls = 5_000_000, maxNamedFilesBytes / 5_000_000
		_, anyRoom := useRooms(t, smallNamedFilesBytes, maxNamedFilesBytes)
		other := fill(t, anyRoom, maxNamedFilesBytes)
		time.AfterFunc(time.Minute, other.Close)
		var read atomic.Int64
		serveFilesOf(t, known, func() (int64, io.Reader) {
			time.Sleep(10 * time.Second)
			return text / 4 * 3, zeros{&read}
		})
		start := time.Now()
		ended := make(chan error)
		for range calls {
			go func() {
				body, err := newInvokeBody(t.Context(), requestWithFiles(1, "image"))
				if err == nil {
					body.close()
				}
				ended <- err
			}()
		}
		for range calls {
			if err := <-ended; err != nil {
				t.Error(err)
			}
		}
		if took := time.Since(start); took != 70*time.Second {
			t.Errorf("the calls took %v, want one download after the wait", took)
		}
	})
}

// stalls gives a few bytes, and then none until ctx ends.
type stalls struct {
	ctx  context.Context
	gave bool
}

func (s *stalls) Read(p []byte) (int, error) {
	if !s.gave {
		s.gave = true
		return min(len(p), 1000), nil
	}
	<-s.ctx.Done()
	return 0, s.ctx.Err()
}

// A file whose length is known and that does not fit is not read any further. The wait
// is for all files together, and during it the call holds nothing.
func TestACallWaitsForAllItsFilesAndHoldsNothing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		smallRoom, anyRoom := useRooms(t, smallNamedFilesBytes, maxNamedFilesBytes)
		other := fill(t, anyRoom, maxNamedFilesBytes-1_000_000)
		defer other.Close()
		leaves := func(n int64) func() { return func() { other.Keep((maxNamedFilesBytes - n) * memoryOfNamedFiles) } }
		time.AfterFunc(time.Minute, leaves(4_100_000)) // enough for two of the three
		time.AfterFunc(2*time.Minute, leaves(4_500_000))
		var read atomic.Int64
		var downloads atomic.Int64
		sizes := []int64{300_000, 1_500_000, 1_500_000}
		files := int64(len(sizes))
		serveFiles(t, nil)
		sharedDownloadClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			before := downloads.Add(1) - 1
			n := sizes[before%files]
			body := io.Reader(io.LimitReader(zeros{&read}, n))
			if n > 1_000_000 && before < files {
				body = &stalls{ctx: req.Context()}
			}
			return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"image/png"}},
				Body: io.NopCloser(body), ContentLength: n, Request: req}, nil
		})}
		time.AfterFunc(time.Second, func() {
			if downloads.Load() != files || !free(smallRoom, smallNamedFilesBytes*memoryOfNamedFiles) {
				t.Errorf("%d downloads; want all three measured, and a call that holds nothing while it waits", downloads.Load())
			}
		})
		ctx, cancel := context.WithTimeout(t.Context(), time.Hour)
		defer cancel()
		start := time.Now()
		body, err := newInvokeBody(ctx, requestWithFiles(len(sizes), "image"))
		if err != nil || time.Since(start) != 2*time.Minute || downloads.Load() != 2*files {
			t.Fatalf("error %v after %v and %d downloads, want none after two minutes and six", err, time.Since(start), downloads.Load())
		}
		body.close()
	})
}

// A call whose files are larger each time waits twice at most.
func TestFilesThatGrowEndTheWait(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		_, anyRoom := useRooms(t, smallNamedFilesBytes, maxNamedFilesBytes)
		other := fill(t, anyRoom, maxNamedFilesBytes-1_500_000)
		defer other.Close()
		leaves := func(n int64) func() { return func() { other.Keep((maxNamedFilesBytes - n) * memoryOfNamedFiles) } }
		time.AfterFunc(time.Minute, leaves(3_100_000)) // enough for the file as it was at first
		time.AfterFunc(2*time.Minute, leaves(9_000_000))
		time.AfterFunc(3*time.Minute, other.Close)
		var read atomic.Int64
		size := int64(1_500_000)
		serveFilesOf(t, false, func() (int64, io.Reader) {
			size += 750_000
			return size, zeros{&read}
		})
		ctx, cancel := context.WithTimeout(t.Context(), time.Hour)
		defer cancel()
		start := time.Now()
		body, err := newInvokeBody(ctx, requestWithFiles(1, "image"))
		if err != nil || time.Since(start) != 3*time.Minute || size != 1_500_000+3*750_000 {
			t.Fatalf("error %v after %v with a file of %d bytes, want the third download when there is room for the most", err, time.Since(start), size)
		}
		body.close()
	})
}

// A call that goes on in the common room leaves the one of the small files at once.
func TestALargeFileLeavesTheRoomOfTheSmall(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		smallRoom, _ := useRooms(t, smallNamedFilesBytes, maxNamedFilesBytes)
		var read atomic.Int64
		downloads := 0
		serveFilesOf(t, false, func() (int64, io.Reader) {
			if downloads++; downloads == 3 && !free(smallRoom, smallNamedFilesBytes*memoryOfNamedFiles) {
				t.Error("the call holds room among the small files beside its own")
			}
			return []int64{300_000, 1_500_000, 1}[downloads-1], zeros{&read}
		})
		body, err := newInvokeBody(t.Context(), requestWithFiles(3, "image"))
		if err != nil {
			t.Fatal(err)
		}
		body.close()
	})
}

// A small call that waits for Bedrock leaves the room of those that load.
func TestASmallCallLeavesTheRoomOfTheSmall(t *testing.T) {
	const text = 40_000
	smallRoom, anyRoom := useRooms(t, text, maxNamedFilesBytes)
	var read atomic.Int64
	serveFiles(t, func(*http.Request) io.ReadCloser { return io.NopCloser(io.LimitReader(zeros{&read}, text/4*3)) })
	body, err := newInvokeBody(t.Context(), requestWithFiles(1, "image"))
	if err != nil {
		t.Fatal(err)
	}
	rest := int64(maxNamedFilesBytes*memoryOfNamedFiles - text)
	if !free(smallRoom, text*memoryOfNamedFiles) || !free(anyRoom, rest) || free(anyRoom, rest+1) {
		t.Error("the call does not hold its files once, in the common room")
	}
	body.close()
	if !free(anyRoom, rest+text) {
		t.Error("a call that ended holds room")
	}
}

func TestTheWaitForRoomEndsWithTheCall(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		smallRoom, anyRoom := useRooms(t, smallNamedFilesBytes, maxNamedFilesBytes)
		defer fill(t, smallRoom, smallNamedFilesBytes).Close()
		defer fill(t, anyRoom, maxNamedFilesBytes).Close()
		serveFiles(t, func(*http.Request) io.ReadCloser { return io.NopCloser(strings.NewReader("a")) })
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		_, err := newInvokeBody(ctx, requestWithFiles(1, "image"))
		checkEndedBeforeCall(t, err)
	})
}

// Large files, slow servers and the calls before it do not make a small file wait.
func TestASmallFileDoesNotWaitForOtherCalls(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		useRooms(t, 2*smallNamedFilesBytes, maxNamedFilesBytes)
		var read atomic.Int64
		ctx, cancel := context.WithCancel(t.Context())
		ended := make(chan error)
		for _, length := range []int64{maxNamedFilesBytes / 4 * 3, 30_000, 30_000, 30_000, 30_000, 30_000} {
			serveFiles(t, func(req *http.Request) io.ReadCloser {
				return io.NopCloser(io.MultiReader(io.LimitReader(zeros{&read}, 3_000), hanging{req.Context()}))
			})
			slow := sharedDownloadClient.Transport
			sharedDownloadClient = &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
				resp, err := slow.RoundTrip(req)
				resp.ContentLength = length
				return resp, err
			})}
			go func() {
				_, err := newInvokeBody(ctx, requestWithFiles(1, "image"))
				ended <- err
			}()
			synctest.Wait()
		}
		serveFiles(t, func(*http.Request) io.ReadCloser { return io.NopCloser(io.LimitReader(zeros{&read}, 150_000)) })
		start := time.Now()
		body, err := newInvokeBody(t.Context(), requestWithFiles(5, "image"))
		if err != nil || time.Since(start) != 0 {
			t.Errorf("error %v after a wait of %v, want neither", err, time.Since(start))
		} else {
			body.close()
		}
		cancel()
		for range 6 {
			<-ended
		}
	})
}

// A call that waits for its files does not hold one of the provider's slots.
func TestAWaitForFilesHoldsNoSlot(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			loading := make(chan struct{})
			serveFiles(t, func(req *http.Request) io.ReadCloser {
				close(loading)
				return io.NopCloser(hanging{req.Context()})
			})
			p := bedrockAt(t, func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusBadRequest) })
			slots := admission.New(t.Name(), 1, time.Millisecond)
			t.Cleanup(slots.Close)
			p.slots = slots
			ctx, cancel := context.WithCancel(t.Context())
			ended := make(chan error, 1)
			go func() { ended <- chatError(p, ctx, requestWithFiles(1, "image"), stream) }()
			<-loading
			text := &models.ChatCompletionRequest{Model: "anthropic.claude-sonnet-4-20250514-v1:0",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
			if err := chatError(p, t.Context(), text, stream); err == nil || models.IsProviderBusy(err) {
				t.Errorf("error %v, want the answer of Bedrock", err)
			}
			cancel()
			<-ended
		})
	}
}

// A file whose server says that it is too large is refused before it is loaded.
func TestAFileThatSaysItIsTooLargeIsNotLoaded(t *testing.T) {
	var read atomic.Int64
	serveFilesOf(t, true, func() (int64, io.Reader) { return maxNamedFilesBytes/4*3 + 1, zeros{&read} })
	_, err := newInvokeBody(t.Context(), requestWithFiles(1, "image"))
	var refused *models.APIError
	if !errors.As(err, &refused) || refused.Status != http.StatusRequestEntityTooLarge || !models.NotSent(err) || read.Load() != 0 {
		t.Errorf("error %v after %d bytes, want 413 after none", err, read.Load())
	}
}

// The time of a call can end when all its files are there.
func TestACallThatEndsAfterItsFilesIsNotSent(t *testing.T) {
	ctx, cancel := context.WithDeadline(t.Context(), time.Now().Add(time.Hour))
	defer cancel()
	files := 0
	serveFiles(t, func(*http.Request) io.ReadCloser {
		files++
		return io.NopCloser(io.MultiReader(strings.NewReader("a file"), readerFunc(func([]byte) (int, error) { cancel(); return 0, io.EOF })))
	})
	if _, err := newInvokeBody(ctx, requestWithFiles(1, "image")); !models.NotSent(err) || files != 1 {
		t.Errorf("error %v after %d files, want an end before the call", err, files)
	}
}

type readerFunc func([]byte) (int, error)

func (f readerFunc) Read(p []byte) (int, error) { return f(p) }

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

// The wait is for the files as far as they came, also one that broke off.
func TestABrokenFileDoesNotMakeACallWaitForAll(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		_, anyRoom := useRooms(t, smallNamedFilesBytes, maxNamedFilesBytes)
		other := fill(t, anyRoom, maxNamedFilesBytes)
		defer other.Close()
		leaves := func(n int64) func() { return func() { other.Keep((maxNamedFilesBytes - n) * memoryOfNamedFiles) } }
		time.AfterFunc(time.Minute, leaves(2_500_000)) // enough for the whole file alone
		time.AfterFunc(2*time.Minute, leaves(3_100_000))
		var read atomic.Int64
		broken := false
		serveFiles(t, func(*http.Request) io.ReadCloser {
			file := io.LimitReader(zeros{&read}, 1_500_000)
			if broken = !broken; !broken {
				file = io.MultiReader(io.LimitReader(file, 750_000), brokenReader{})
			}
			return io.NopCloser(file)
		})
		ctx, cancel := context.WithTimeout(t.Context(), time.Hour)
		defer cancel()
		start := time.Now()
		body, err := newInvokeBody(ctx, requestWithFiles(2, "image"))
		if err != nil || time.Since(start) != 2*time.Minute {
			t.Fatalf("error %v after %v, want none after two minutes", err, time.Since(start))
		}
		defer body.close()
		if got := strings.Count(string(body.data), strings.Repeat("A", 2_000_000)); got != 1 {
			t.Errorf("the request has %d files, want the one that is whole", got)
		}
	})
}

// A call holds its files once while they are sent, and nothing soon after that, however
// long the answer is.
func TestTheRoomOfFilesIsGivenBack(t *testing.T) {
	const text = 40_000 // base64 of 30,000 bytes
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			smallRoom, anyRoom := useRooms(t, text, maxNamedFilesBytes)
			defer fill(t, anyRoom, maxNamedFilesBytes).Close()
			var read atomic.Int64
			serveFiles(t, func(*http.Request) io.ReadCloser { return io.NopCloser(io.LimitReader(zeros{&read}, 30_000)) })
			var less, more, all bool
			p := bedrockAt(t, func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				less, more = free(smallRoom, text*(memoryOfNamedFiles-1)), free(smallRoom, text*(memoryOfNamedFiles-1)+1)
				w.(http.Flusher).Flush() // the answer begins
				for deadline := time.Now().Add(5 * time.Second); !all && time.Now().Before(deadline); time.Sleep(time.Millisecond) {
					all = free(smallRoom, text*memoryOfNamedFiles)
				}
			})
			_ = chatError(p, t.Context(), requestWithFiles(1, "image"), stream)
			if !less || more {
				t.Errorf("while Bedrock works: free without the files %v, and one byte more %v; want true and false", less, more)
			}
			if !all {
				t.Error("the call holds room while the answer comes")
			}
		})
	}
}

// To sign the request reads its body too. That does not end it.
func TestABodyIsKeptUntilAllOfItIsSent(t *testing.T) {
	serveFiles(t, func(*http.Request) io.ReadCloser { return io.NopCloser(strings.NewReader("a file")) })
	body, err := newInvokeBody(t.Context(), requestWithFiles(1, "image"))
	if err != nil {
		t.Fatal(err)
	}
	defer body.close()
	req, err := body.request(t.Context(), "http://bedrock.example")
	if err != nil {
		t.Fatal(err)
	}
	if err := signRequest(req, &Credentials{AccessKeyID: "a", SecretAccessKey: "b"}, "us-east-1", "bedrock"); err != nil {
		t.Fatal(err)
	}
	want := string(body.data)
	again, _ := req.GetBody()
	if all, _ := io.ReadAll(again); string(all) != want {
		t.Error("the body cannot be sent again")
	}
	half := make([]byte, len(want)/2)
	if _, err := io.ReadFull(req.Body, half); err != nil {
		t.Fatal(err)
	}
	rest, err := io.ReadAll(req.Body)
	if err != nil || string(half)+string(rest) != want || req.ContentLength != int64(len(want)) {
		t.Errorf("sent %d of %d bytes, error %v", len(half)+len(rest), len(want), err)
	}
	body.close()
	if again, _ := req.GetBody(); !gone(body) {
		t.Error("the body is still there after the call")
	} else if _, err := io.ReadAll(again); err == nil {
		t.Error("a body that is gone is sent as an empty one")
	}
}

func gone(b *invokeBody) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.data == nil
}

// Bedrock can work for minutes. The body is not kept for so long, but it can be sent
// again on another connection.
func TestABodyThatWasSentIsNotKept(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		_, anyRoom := useRooms(t, smallNamedFilesBytes, maxNamedFilesBytes)
		var read atomic.Int64
		serveFiles(t, func(*http.Request) io.ReadCloser { return io.NopCloser(io.LimitReader(zeros{&read}, 1_500_000)) })
		body, err := newInvokeBody(t.Context(), requestWithFiles(1, "image"))
		if err != nil {
			t.Fatal(err)
		}
		defer body.close()
		req, err := body.request(t.Context(), "http://bedrock.example")
		if err != nil {
			t.Fatal(err)
		}
		send := func(r io.Reader) {
			t.Helper()
			if n, err := io.Copy(io.Discard, r); err != nil || n != req.ContentLength {
				t.Fatalf("sent %d bytes, error %v", n, err)
			}
		}
		send(req.Body)
		time.Sleep(resendTime - 1)
		again, _ := req.GetBody()
		time.Sleep(time.Hour) // a slow connection
		send(again)
		time.Sleep(resendTime - 1)
		third, _ := req.GetBody()
		send(third) // the time begins again
		time.Sleep(resendTime - 1)
		if gone(body) {
			t.Error("the body is gone before it can fail")
		}
		time.Sleep(2)
		synctest.Wait()
		if !gone(body) || !free(anyRoom, maxNamedFilesBytes*memoryOfNamedFiles) {
			t.Error("the body is kept while Bedrock works")
		}
	})
}
