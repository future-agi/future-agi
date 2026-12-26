package models

import (
	"encoding/json"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

// Go can give the memory of an old message to a new one before the cleanup of the
// old one has run. The new message must still get its own summary. A wrong summary
// is the only way to fail, however the garbage collector runs.
func TestParsedContentAfterItsMemoryIsReused(t *testing.T) {
	const image = `[{"type":"image_url","image_url":{"url":"https://x.invalid/a.png"}}]`
	// A text that starts with "image" has an entry too.
	text := `[{"type":"text","text":"image"}]`
	text = strings.Replace(text, "image", "image"+strings.Repeat("a", len(image)-len(text)), 1)
	stop := time.Now().Add(2 * time.Second)
	var wg sync.WaitGroup
	for w := range 4 {
		wg.Go(func() {
			for i := w; time.Now().Before(stop) && !t.Failed(); i++ {
				content := text
				if i%2 == 0 {
					content = image
				}
				var req ChatCompletionRequest
				if err := json.Unmarshal([]byte(`{"messages":[{"role":"user","content":`+content+`}]}`), &req); err != nil {
					t.Error(err)
					return
				}
				got := req.Messages[0].ParsedContent()
				if got.HasImage != (i%2 == 0) || got.StrictText == got.HasImage {
					t.Errorf("message %d: HasImage = %v, StrictText = %v for %s: the summary of another message", i, got.HasImage, got.StrictText, content)
				}
			}
		})
	}
	wg.Wait()
}

func TestContentCacheEntriesGoAwayWithTheirMessages(t *testing.T) {
	const requests, messages = 10, 10 * maxRequestEntries
	mine := func() (n int) {
		contentCacheRegistry.Range(func(k, _ any) bool {
			if k.(contentCacheKey).len > 1<<10 {
				n++
			}
			return true
		})
		return n
	}
	func() {
		content := `,{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://x.invalid/` + strings.Repeat("a", 1<<10) + `"}}]}`
		reqs := make([]ChatCompletionRequest, requests)
		for i := range reqs {
			if err := json.Unmarshal([]byte(`{"messages":[`+strings.Repeat(content, maxRequestEntries)[1:]+`]}`), &reqs[i]); err != nil {
				t.Fatal(err)
			}
		}
		if n := mine(); n < messages {
			t.Fatalf("%d entries while %d messages are in use", n, messages)
		}
		runtime.KeepAlive(reqs)
	}()
	for deadline := time.Now().Add(time.Minute); mine() > messages/100; time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("%d entries left after the messages are gone", mine())
		}
		runtime.GC()
	}
}
