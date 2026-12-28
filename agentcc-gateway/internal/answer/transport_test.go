package answer

import (
	"io"
	"io/fs"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"runtime/debug"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestUnread(t *testing.T) {
	const mib = 1 << 20
	for _, tt := range []struct {
		container int64
		want      float64 // MiB
	}{{512 * mib, 0.25}, {1024 * mib, 0.25}, {2048 * mib, 0.51}, {4096 * mib, 1.02}, {8192 * mib, 2.05}, {16384 * mib, 4}, {65536 * mib, 4}} {
		got := float64(unread(tt.container/5*4)) / mib
		if math.Abs(got-tt.want) > 0.01 {
			t.Errorf("%d MiB: %.2f MiB for each unread answer, want %.2f", tt.container/mib, got, tt.want)
		}
	}
	if got := unread(math.MaxInt64); got != 4*mib {
		t.Errorf("without a limit: %d", got)
	}
}

// The provider sends until the connection takes no more.
func TestAnUnreadAnswerHoldsWhatSuitsTheMemory(t *testing.T) {
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(800 << 20))
	const size = 9 << 20
	var sent atomic.Int64
	s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		part := make([]byte, 16<<10)
		for range size / len(part) {
			if _, err := w.Write(part); err != nil {
				return
			}
			sent.Add(int64(len(part)))
		}
	}))
	s.EnableHTTP2 = true
	s.StartTLS()
	defer s.Close()
	c := s.Client()
	c.Transport = Transport(c.Transport.(*http.Transport))

	r, err := c.Get(s.URL)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Body.Close()
	if r.ProtoMajor != 2 {
		t.Fatalf("HTTP/%d", r.ProtoMajor)
	}
	for before := int64(-1); before != sent.Load(); time.Sleep(200 * time.Millisecond) {
		before = sent.Load()
	}
	if got := sent.Load(); got > 512<<10 {
		t.Errorf("the provider sent %d KiB of an answer that nobody reads", got>>10)
	}
	if n, err := io.Copy(io.Discard, r.Body); n != size || err != nil {
		t.Errorf("read %d bytes, %v", n, err)
	}
}

// Files with one client whose answers do not come from a model.
var otherTransports = map[string]string{
	"providers/gauth/gauth.go":       "tokens of the cloud's metadata server",
	"providers/bedrock/translate.go": "files that a request names",
	"providers/registry.go":          "the list of a provider's models",
}

func TestEveryClientThatCallsModelsUsesTransport(t *testing.T) {
	literal := regexp.MustCompile(`.*\bhttp\.Transport\{`)
	found := 0
	for _, dir := range []string{"providers", "accountpool"} {
		err := filepath.WalkDir(filepath.Join("..", dir), func(path string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
				return err
			}
			text, err := os.ReadFile(path)
			name := filepath.ToSlash(strings.TrimPrefix(path, ".."+string(filepath.Separator)))
			lines := literal.FindAllString(string(text), -1)
			if otherTransports[name] != "" {
				if len(lines) != 1 {
					t.Errorf("%s: %d transports, want the one for %s", name, len(lines), otherTransports[name])
				}
				return err
			}
			for _, line := range lines {
				found++
				if !strings.HasSuffix(line, "answer.Transport(&http.Transport{") {
					t.Errorf("%s: %q does not go through answer.Transport", name, strings.TrimSpace(line))
				}
			}
			return err
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	if found == 0 {
		t.Error("found no transport")
	}
}
