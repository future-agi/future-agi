package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

// A data address can have parameters before ";base64" (RFC 2397). jsPDF puts a file name
// there. The file reaches the provider, without the parameters.
func TestAFileWhoseDataAddressHasParametersReachesTheProvider(t *testing.T) {
	const (
		picture = "iVBORw0KGgo="
		pdf     = "JVBERi0xLjQ="
	)
	image := `{"type":"image_url","image_url":{"url":"data:image/png;name=a.png;base64,` + picture + `"}}`
	file := `{"type":"file","file":{"filename":"a.pdf","file_data":"data:application/pdf;filename=generated.pdf;base64,` + pdf + `"}}`
	capitals := strings.Replace(image, "data:image/png;name=a.png;base64", "DATA:IMAGE/PNG;BASE64", 1)
	for _, tc := range []struct {
		name    string
		adapter int
		part    string
		want    string
	}{
		{"anthropic picture", 2, image, `"media_type":"image/png","data":"` + picture + `"`},
		{"anthropic pdf", 2, file, `"media_type":"application/pdf","data":"` + pdf + `"`},
		{"gemini picture", 3, image, `"mimeType":"image/png","data":"` + picture + `"`},
		{"gemini pdf", 3, file, `"mimeType":"application/pdf","data":"` + pdf + `"`},
		{"bedrock picture", 5, image, `"media_type":"image/png","data":"` + picture + `"`},
		{"anthropic capitals", 2, capitals, `"media_type":"image/png","data":"` + picture + `"`},
		{"gemini capitals", 3, capitals, `"mimeType":"IMAGE/PNG","data":"` + picture + `"`},
		{"bedrock capitals", 5, capitals, `"media_type":"image/png","data":"` + picture + `"`},
		{"converse picture", 6, image, `"image":{"format":"png","source":{"bytes":"` + picture + `"}}`},
		{"converse capitals", 6, capitals, `"image":{"format":"png","source":{"bytes":"` + picture + `"}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := upInt2Adapters[tc.adapter]
			var mu sync.Mutex
			var sent string
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					w.WriteHeader(http.StatusNotFound)
					return
				}
				body, _ := io.ReadAll(r.Body)
				mu.Lock()
				sent = string(body)
				mu.Unlock()
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, upInt2Body(a, ""))
			}))
			defer up.Close()
			g := upInt2Gateway(t, a, up.URL)
			w := postAs(g.srv, managedOrgKey, "/v1/chat/completions",
				fmt.Sprintf(`{"model":%q,"max_tokens":64,"messages":[{"role":"user","content":[{"type":"text","text":"What is this?"},%s]}]}`, a.model, tc.part))
			mu.Lock()
			defer mu.Unlock()
			if w.Code != http.StatusOK || !strings.Contains(sent, tc.want) {
				t.Errorf("HTTP %d, sent %s, want it to have %s; the caller got %v %s", w.Code, sent, tc.want, w.Header(), w.Body.String())
			}
			if drops := w.Header().Get("X-Agentcc-Translation-Drops"); drops != "" {
				t.Errorf("named %q as left out", drops)
			}
		})
	}
}
