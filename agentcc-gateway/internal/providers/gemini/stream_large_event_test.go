package gemini

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	imageEventHead = `{"candidates":[{"content":{"role":"model","parts":[{"inlineData":{"mimeType":"image/png","data":"`
	imageEventTail = `"}}]},"finishReason":"STOP"}]}`
	textEvent      = `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"Here it is: "}]}}]}` + "\n\n"
)

// twoMiBImage is base64 text of 2 MiB, about what a 1.5 MiB image takes.
func twoMiBImage() string { return strings.Repeat("QUJD", 1<<19) }

// assertImageChunk checks that chunk ends the stream with the whole image. It
// reports sizes only, since the content has megabytes.
func assertImageChunk(t *testing.T, chunk models.StreamChunk, image string) {
	t.Helper()
	if len(chunk.Choices) != 1 || chunk.Choices[0].Delta.Content == nil {
		t.Fatalf("the image chunk has %d choices or no content", len(chunk.Choices))
	}
	choice := chunk.Choices[0]
	if got, want := *choice.Delta.Content, "![image](data:image/png;base64,"+image+")"; got != want {
		t.Errorf("image content has %d bytes and differs from the %d bytes sent", len(got), len(want))
	}
	if choice.FinishReason == nil || *choice.FinishReason != "stop" {
		t.Error("the image chunk does not end the stream with stop")
	}
}

func TestStreamChatCompletion_LargeImageEvent(t *testing.T) {
	image := twoMiBImage()
	atLimit := strings.Repeat("A", maxStreamData-len(imageEventHead)-len(imageEventTail))
	for _, tc := range []struct {
		name  string
		image string
		body  string
	}{
		{"one data line", image, "data: " + imageEventHead + image + imageEventTail + "\n\n"},
		{"several data lines", image, "data: {\"candidates\":[{\"content\":{\"parts\":[\r\n" +
			`data: {"inlineData":{"mimeType":"image/png","data":"` + image + "\"}}\r\n" +
			"data: ]},\"finishReason\":\"STOP\"}]}\r\n\r\n"},
		{"at the limit", atLimit, "data: " + imageEventHead + atLimit + imageEventTail + "\r\n\r\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			chunks, err := readChatStream(t, tc.body)
			if err != nil || len(chunks) != 1 {
				t.Fatalf("got %d chunks and error %v, want the image chunk", len(chunks), err)
			}
			assertImageChunk(t, chunks[0], tc.image)
		})
	}
}

func TestStreamChatCompletion_TextThenLargeImage(t *testing.T) {
	image := twoMiBImage()
	chunks, err := readChatStream(t, textEvent+"data: "+imageEventHead+image+imageEventTail+"\n\n")
	if err != nil || len(chunks) != 2 {
		t.Fatalf("got %d chunks and error %v, want the text and the image", len(chunks), err)
	}
	first := chunks[0].Choices
	if len(first) != 1 || first[0].Delta.Content == nil || *first[0].Delta.Content != "Here it is: " {
		t.Errorf("first chunk = %+v, want the text", first)
	}
	assertImageChunk(t, chunks[1], image)
}

func TestStreamChatCompletion_VertexLargeImageEvent(t *testing.T) {
	image := twoMiBImage()
	p := vertexProvider(t, vertexHost, &upstream{body: "data: " + imageEventHead + image + imageEventTail + "\n\n"})
	stream, errs := p.StreamChatCompletion(context.Background(), ask("vertex_ai/gemini-3.8-flash"))
	var chunks []models.StreamChunk
	for chunk := range stream {
		chunks = append(chunks, chunk)
	}
	if err := <-errs; err != nil || len(chunks) != 1 {
		t.Fatalf("got %d chunks and error %v, want the image chunk", len(chunks), err)
	}
	assertImageChunk(t, chunks[0], image)
}

// The gateway stops reading an event that does not end, and the text that came
// ahead of it is still delivered.
func TestStreamChatCompletion_EndlessEventStopsAtTheLimit(t *testing.T) {
	const most = 4 * maxStreamData
	sent := make(chan int, 1)
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		written := 0
		defer func() { sent <- written }()
		if _, err := io.WriteString(w, textEvent+"data: "+imageEventHead); err != nil {
			return
		}
		piece := strings.Repeat("A", 1<<20)
		for written < most {
			if _, err := io.WriteString(w, piece); err != nil {
				return // the gateway gave up on the event
			}
			written += len(piece)
		}
	}))
	defer ts.Close()

	req := basicRequest()
	req.Stream = true
	stream, errs := newTestProvider(t, ts.URL).StreamChatCompletion(context.Background(), req)
	chunks := 0
	for range stream {
		chunks++
	}
	err := <-errs
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadGateway {
		t.Errorf("stream ended with %v, want a 502", err)
	}
	if chunks != 1 {
		t.Errorf("got %d chunks, want the text alone", chunks)
	}
	if written := <-sent; written >= most {
		t.Errorf("the gateway read all %d bytes of the event", written)
	}
}

// The native stream has the same bound, with and without the check of its events
// for the access token.
func TestStreamGenerateContent_LargeImageEvent(t *testing.T) {
	body := "data: " + imageEventHead + twoMiBImage() + imageEventTail + "\n\n"
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, body)
	}))
	defer ts.Close()
	for name, p := range map[string]*Provider{
		"gemini": newTestProvider(t, ts.URL),
		"vertex": vertexProvider(t, vertexHost, &upstream{body: body}),
	} {
		t.Run(name, func(t *testing.T) {
			stream, status, err := p.StreamGenerateContent(context.Background(), "gemini-3-pro-image", []byte(`{"contents":[]}`), nil)
			if err != nil || status != http.StatusOK {
				t.Fatalf("status %d, error %v", status, err)
			}
			defer stream.Close()
			got, err := io.ReadAll(stream)
			if err != nil || string(got) != body {
				t.Errorf("relayed %d bytes with error %v, want the %d bytes sent", len(got), err, len(body))
			}
		})
	}
}
