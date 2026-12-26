package azure

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Azure gets the options of the three calls, and its refusal says which field it is about.
func TestAzureTakesMediaOptions(t *testing.T) {
	var got string
	refuse := false
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.Header.Get("Content-Type"), "multipart/") {
			_ = r.ParseMultipartForm(1 << 20)
			got = strings.Join(r.MultipartForm.Value["include[]"], "|")
		} else {
			body, _ := io.ReadAll(r.Body)
			got = string(body)
		}
		if refuse {
			w.WriteHeader(http.StatusBadRequest)
			fmt.Fprint(w, `{"error":{"message":"Unknown parameter","type":"invalid_request_error","param":"background","code":"unknown_parameter"}}`)
			return
		}
		fmt.Fprint(w, `{"created":7,"data":[],"text":"good day"}`)
	}))
	defer upstream.Close()
	p, err := New("azure", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: "azure"})
	if err != nil {
		t.Fatal(err)
	}
	if !p.TakesMediaOptions() {
		t.Error("it says that it takes none")
	}
	picture := &models.ImageRequest{Model: "pictures", Prompt: "a ferry", Options: models.MediaOptions{"background": json.RawMessage(`"red"`)}}
	if _, err := p.CreateImage(context.Background(), picture); err != nil || !strings.Contains(got, `"background":"red"`) {
		t.Errorf("a picture: %v, sent %s", err, got)
	}
	if _, err := p.CreateTranscription(context.Background(), &models.TranscriptionRequest{Model: "words", FileName: "a.wav", FileData: []byte("x"), Options: models.FormOptions{"include[]": {"logprobs", "x"}}}); err != nil || got != "logprobs|x" {
		t.Errorf("a transcription: %v, sent %q", err, got)
	}
	refuse = true
	_, err = p.CreateImage(context.Background(), picture)
	if apiErr, ok := err.(*models.APIError); !ok || apiErr.ProviderParam != "background" {
		t.Errorf("a refusal: %#v", err)
	}
}
