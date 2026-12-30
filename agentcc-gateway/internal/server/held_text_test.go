package server

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"io"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// textCapture is the assembly of a held stream that got text in fragments of n bytes.
func textCapture(t *testing.T, all *heldMemory, text string, n int) *streamCapture {
	t.Helper()
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	c := newStreamCapture(true)
	c.holdAll(rc, all)
	for len(text) > 0 {
		part := text[:min(n, len(text))]
		text = text[len(part):]
		c.observe(models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Content: &part}}}})
	}
	return c
}

// The checks read the text as json.Marshal writes it, wherever a fragment and a block end,
// and whether the blocks are packed or not.
func TestTheTextForTheChecksIsWhatTheStreamSent(t *testing.T) {
	words := func(alphabet string) string {
		letters, r := []rune(alphabet), rand.New(rand.NewPCG(3, 4))
		var out strings.Builder
		for out.Len() < 11*heldBlockSize/2 {
			out.WriteRune(letters[r.IntN(len(letters))])
		}
		return out.String()
	}
	sound, noise := make([]byte, 5*heldBlockSize), rand.New(rand.NewPCG(5, 6))
	for i := range sound {
		sound[i] = byte(noise.Uint32())
	}
	texts := map[string]string{
		"one letter":        "a",
		"letters":           words("abcdefgh \n"),
		"escapes":           words(`"\<>&` + "\t\x00\x7f\u2028\u2029a"),
		"runes of any size": words("aé€😀"),
		"no text at all":    string(sound),
		"base64":            base64.StdEncoding.EncodeToString(sound),
		"a rune cut off":    strings.Repeat("a", heldBlockSize-1) + "😀" + "😀"[:3],
		"a broken rune":     strings.Repeat("a", heldBlockSize-2) + "\xf0\x9f" + "b\xe2\x82",
	}
	for name, text := range texts {
		want, _ := json.Marshal(text)
		for _, n := range []int{7, 1000, heldBlockSize, len(text)} {
			for _, packOver := range []int64{0, 1, 2 * heldBlockSize} {
				all := &heldMemory{packOver: packOver}
				c, resp := textCapture(t, all, text, n), new(models.ChatCompletionResponse)
				packed := 0
				for _, block := range c.choices[0].content.blocks {
					if block.packed {
						packed++
					}
				}
				if len(text) > 5*heldBlockSize && (packed > 1) != (packOver > 0) {
					t.Fatalf("%s, packed over %d: %d blocks are packed", name, packOver, packed)
				}
				c.applyTo(resp)
				if len(resp.Choices) != 1 || !bytes.Equal(resp.Choices[0].Message.Content, want) {
					t.Fatalf("%s in fragments of %d bytes, packed over %d: the checks read another text", name, n, packOver)
				}
				if left := all.taken.Load(); left != 0 || !c.complete() {
					t.Fatalf("%s: %d bytes are still counted, complete %v", name, left, c.complete())
				}
			}
		}
	}
}

// The text of a held stream counts with the rest of it, is packed as the rest is, and is
// no longer counted when the request ends, also when no check has read it.
func TestTheTextForTheChecksCountsAsHeld(t *testing.T) {
	text := strings.Repeat("The answer has many words that come again. ", 5*heldBlockSize/40)
	for packOver, most := range map[int64]int64{0: int64(len(text)), 1: int64(len(text)) / 4} {
		all := &heldMemory{packOver: packOver}
		rc := models.AcquireRequestContext()
		c := newStreamCapture(true)
		c.holdAll(rc, all)
		c.observe(models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}}}})
		if n := all.taken.Load(); n > most || n < most/100 {
			t.Errorf("packed over %d: %d bytes of text count as %d, want %d at most", packOver, len(text), n, most)
		}
		rc.Release()
		if n := all.taken.Load(); n != 0 {
			t.Errorf("packed over %d: after the request %d bytes are still counted", packOver, n)
		}
	}
}

// An answer that can not be put together is one that the checks could not read.
func TestATextThatIsLostIsNotComplete(t *testing.T) {
	c := textCapture(t, &heldMemory{packOver: 1}, strings.Repeat("words ", heldBlockSize), 1000)
	c.choices[0].content.blocks[1].data = []byte("not packed")
	c.applyTo(new(models.ChatCompletionResponse))
	if c.complete() {
		t.Error("the checks would pass an answer that they did not read")
	}
	for _, text := range []string{"short", strings.Repeat("words ", heldBlockSize)} {
		c, resp := textCapture(t, new(heldMemory), text, 1000), new(models.ChatCompletionResponse)
		if c.applyTo(resp); !c.complete() || resp.Extra["agentcc_capture_incomplete"] == nil {
			t.Fatalf("complete %v, extra %v; want an answer that is read in full and has no finish reason", c.complete(), resp.Extra)
		}
		if c.applyTo(new(models.ChatCompletionResponse)); c.complete() {
			t.Errorf("%d bytes were taken twice, and the checks would pass the empty text", len(text))
		}
	}
}

// heldMessages is the reading of a held Responses API stream whose messages came in turns, in
// fragments of n bytes, the last message first. It gives the whole text as it came, too.
func heldMessages(t *testing.T, all *heldMemory, texts []string, n int) (*responsesEvents, string) {
	t.Helper()
	e := newResponsesEvents(textCapture(t, all, "", n)).(*responsesEvents)
	var sent strings.Builder
	for rest := slices.Clone(texts); strings.Join(rest, "") != ""; {
		for place, text := range slices.Backward(rest) {
			part := text[:min(n, len(text))]
			rest[place] = text[len(part):]
			sent.WriteString(part)
			e.text(0, part)
			e.inMessage(responsesItemKey{place: place})
		}
	}
	return e, sent.String()
}

// The checks read each message of a held stream by itself as it was sent, beside the whole
// text, wherever a message and a block end.
func TestEachMessageOfAHeldStreamIsWhatItSent(t *testing.T) {
	noise, sound := rand.New(rand.NewPCG(7, 8)), make([]byte, 3*heldBlockSize)
	for i := range sound {
		sound[i] = byte(noise.Uint32())
	}
	words := strings.Repeat("The answer has many words. ", heldBlockSize/9)
	for name, texts := range map[string][]string{
		"two messages":     {words, strings.ToUpper(words)},
		"three messages":   {words, "short", strings.ToUpper(words)},
		"no text at all":   {string(sound), words},
		"runes at the end": {words + "\xf0\x9f", "\x98\x80" + words},
	} {
		for _, n := range []int{1000, heldBlockSize, heldBlockSize + 1, 4 * heldBlockSize} {
			for _, packOver := range []int64{0, 1} {
				all, resp := &heldMemory{packOver: packOver}, new(models.ChatCompletionResponse)
				e, sent := heldMessages(t, all, texts, n)
				want, _ := json.Marshal(sent)
				e.out.applyTo(resp)
				if len(resp.Choices) != 1 || !bytes.Equal(resp.Choices[0].Message.Content, want) || !slices.Equal(resp.Choices[0].MessageTexts, texts) {
					t.Fatalf("%s in fragments of %d bytes, packed over %d: the checks read other messages", name, n, packOver)
				}
				if left := all.taken.Load(); left != 0 || !e.out.complete() {
					t.Fatalf("%s: %d bytes are still counted, complete %v", name, left, e.out.complete())
				}
			}
		}
	}
}

// When a part is lost, no check reads a message that is too short for the whole one.
func TestAMessageThatIsLostIsNotRead(t *testing.T) {
	words := strings.Repeat("words ", heldBlockSize)
	for _, packOver := range []int64{0, 1} {
		e, _ := heldMessages(t, &heldMemory{packOver: packOver}, []string{words, words}, 1000)
		block := &e.out.choices[0].content.blocks[1]
		block.data = block.data[:len(block.data)/2]
		resp := new(models.ChatCompletionResponse)
		if e.out.applyTo(resp); e.out.complete() || len(resp.Choices) != 1 || resp.Choices[0].MessageTexts != nil {
			t.Errorf("packed over %d: complete %v; want an answer that is not, with no messages", packOver, e.out.complete())
		}
	}
}

// The last event of a stream tells its messages apart when it has the text that was held.
// To compare them takes nothing out.
func TestTheLastEventTellsTheMessagesOfAHeldStreamApart(t *testing.T) {
	first, second := strings.Repeat("words ", heldBlockSize/2), strings.Repeat("WORDS ", heldBlockSize/3)
	for _, packOver := range []int64{0, 1} {
		for name, tc := range map[string]struct{ whole, want []string }{
			"the same text":        {[]string{first, second}, []string{first, second}},
			"another text":         {[]string{first, second[:len(second)-1] + "!"}, nil},
			"another first letter": {[]string{"W" + first[1:], second}, nil},
			"a shorter text":       {[]string{first, second[1:]}, nil},
			"a longer text":        {[]string{first, second + "more"}, nil},
			"only its beginning":   {[]string{first, second[:len(second)-1]}, nil},
		} {
			all, resp := &heldMemory{packOver: packOver}, new(models.ChatCompletionResponse)
			e := newResponsesEvents(textCapture(t, all, first+second, 1000)).(*responsesEvents)
			before := all.taken.Load()
			if e.wholeMessages(tc.whole); all.taken.Load() != before {
				t.Errorf("%s, packed over %d: %d of %d bytes are still counted", name, packOver, all.taken.Load(), before)
			}
			e.out.applyTo(resp)
			if text, _ := guardrails.ContentText(resp.Choices[0].Message.Content); !e.out.complete() || text != first+second || !slices.Equal(resp.Choices[0].MessageTexts, tc.want) {
				t.Errorf("%s, packed over %d: complete %v, %d bytes of text and %d messages", name, packOver, e.out.complete(), len(text), len(resp.Choices[0].MessageTexts))
			}
		}
		letters := strings.Repeat("a", 3*heldBlockSize)
		content := &textCapture(t, &heldMemory{packOver: packOver}, letters, 1000).choices[0].content
		if !content.holds(letters) {
			t.Errorf("packed over %d: the text is not the one that was held", packOver)
		}
		content.blocks[1].data = content.blocks[1].data[:len(content.blocks[1].data)/2]
		if content.holds(letters) {
			t.Errorf("packed over %d: a text that lost a part is the same", packOver)
		}
		content = &textCapture(t, &heldMemory{packOver: packOver}, letters, 1000).choices[0].content
		if err := content.writeTo(io.Discard); err != nil || content.holds(letters) {
			t.Errorf("packed over %d: a text that was taken is the same, error %v", packOver, err)
		}
	}
}

// After a panic in the handler the stream can still be read while the request ends.
func TestATextThatComesAfterTheRequestIsNotCounted(t *testing.T) {
	text := strings.Repeat("words ", heldBlockSize)
	chunk := models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}}}}
	all := new(heldMemory)
	for range 50 {
		rc := models.AcquireRequestContext()
		c := newStreamCapture(true)
		c.holdAll(rc, all)
		var wg sync.WaitGroup
		wg.Go(func() {
			for range 5 {
				c.observe(chunk)
			}
		})
		rc.Release()
		wg.Wait()
	}
	if n := all.taken.Load(); n != 0 {
		t.Errorf("%d bytes are still counted", n)
	}
}

// countingClient knows how much was still counted when it got its last bytes.
type countingClient struct {
	*httptest.ResponseRecorder
	all  *heldMemory
	left int64
}

func (c *countingClient) Write(p []byte) (int, error) {
	c.left = c.all.taken.Load()
	return c.ResponseRecorder.Write(p)
}

// The text is let go before the client gets the stream, also when the streaming checker
// has read it and the checks at the end do not.
func TestStreamHold_TheTextIsGoneWhenTheClientGetsTheStream(t *testing.T) {
	text := strings.Repeat("words ", heldBlockSize/2)
	for name, setup := range map[string]postBlockSetup{
		"a check at the end":    {orgCheck: true},
		"the streaming checker": {staticRule: leakageCheck, streaming: &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "stop"}},
	} {
		setup.upstream, setup.checkTimeout = serveStreamedAnswer([]string{text}), 30*time.Second
		g := newPostBlockGateway(t, setup)
		client := &countingClient{ResponseRecorder: httptest.NewRecorder(), all: &g.srv.handlers.held, left: -1}
		req := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/v1/chat/completions", strings.NewReader(answerChatBody(true)))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+postBlockKey)
		g.srv.httpServer.Handler.ServeHTTP(client, req)
		if got := client.Body.String(); !strings.Contains(got, text) {
			t.Fatalf("%s: status %d without the whole text: %.300s", name, client.Code, got)
		}
		if client.left != 0 {
			t.Errorf("%s: %d bytes are still counted when the client gets the end", name, client.left)
		}
	}
}
