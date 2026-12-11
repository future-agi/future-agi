package server

import (
	"bytes"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestFileRoutesHonourNetworkRules(t *testing.T) {
	policies := []struct {
		name    string
		global  config.IPACLConfig
		allowed []string
	}{
		{name: "key", allowed: []string{"192.0.2.10/32"}},
		{name: "global", global: config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10/32"}}},
	}
	routes := []struct {
		name   string
		method string
		path   string
		call   func(h *Handlers) http.HandlerFunc
		body   string
	}{
		{"list", http.MethodGet, "/v1/files", func(h *Handlers) http.HandlerFunc { return h.ListFiles }, ""},
		{"get", http.MethodGet, "/v1/files/f", func(h *Handlers) http.HandlerFunc { return h.GetFile }, ""},
		{"content", http.MethodGet, "/v1/files/f/content", func(h *Handlers) http.HandlerFunc { return h.GetFileContent }, "stored-bytes"},
		{"delete", http.MethodDelete, "/v1/files/f", func(h *Handlers) http.HandlerFunc { return h.DeleteFile }, ""},
	}
	for _, p := range policies {
		for _, route := range routes {
			t.Run(p.name+"/"+route.name, func(t *testing.T) {
				s := asyncNetworkTestServer(t, p.global, nil, p.allowed, false)
				h := s.handlers
				newRequest := func(source, fileID string) *http.Request {
					r := httptest.NewRequest(route.method, route.path+"?file_id="+fileID, nil)
					r.Header.Set("Authorization", "Bearer "+asyncNetworkKey)
					r.RemoteAddr = source
					return r
				}
				meta := h.fileStore.Upload(extractOrgID(newRequest("192.0.2.10:1234", ""), h), "a.txt", "assistants", []byte("stored-bytes"))

				refused := newRequest("192.0.2.11:1234", meta.ID)
				caller, ok := h.asyncCaller(httptest.NewRecorder(), refused)
				if !ok {
					t.Fatal("test key was not recognised")
				}
				want := httptest.NewRecorder()
				models.WriteError(want, h.resultNetworkAdmission(refused, &caller))
				if want.Code != http.StatusForbidden {
					t.Fatalf("policy refusal is %d; want 403", want.Code)
				}
				w := httptest.NewRecorder()
				route.call(h)(w, refused)
				if w.Code != want.Code || w.Body.String() != want.Body.String() {
					t.Errorf("refused caller got %d %s; want %d %s", w.Code, w.Body.String(), want.Code, want.Body.String())
				}
				if h.fileStore.Get(meta.ID, extractOrgID(refused, h)) == nil {
					t.Error("refused request removed the file")
				}

				w = httptest.NewRecorder()
				route.call(h)(w, newRequest("192.0.2.10:1234", meta.ID))
				if w.Code != http.StatusOK {
					t.Fatalf("allowed caller got %d: %s", w.Code, w.Body.String())
				}
				if route.body != "" && w.Body.String() != route.body {
					t.Errorf("allowed caller got body %q; want %q", w.Body.String(), route.body)
				}
				if route.name == "delete" && h.fileStore.Count() != 0 {
					t.Error("allowed delete left the file in place")
				}
			})
		}
	}
}

func TestFileUploadHonoursNetworkRules(t *testing.T) {
	policies := []struct {
		name    string
		global  config.IPACLConfig
		allowed []string
	}{
		{name: "key", allowed: []string{"192.0.2.10/32"}},
		{name: "global", global: config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10/32"}}},
	}
	for _, p := range policies {
		t.Run(p.name, func(t *testing.T) {
			s := asyncNetworkTestServer(t, p.global, nil, p.allowed, false)
			h := s.handlers
			newUpload := func(source string) *http.Request {
				var body bytes.Buffer
				form := multipart.NewWriter(&body)
				if err := form.WriteField("purpose", "assistants"); err != nil {
					t.Fatal(err)
				}
				part, err := form.CreateFormFile("file", "a.txt")
				if err != nil {
					t.Fatal(err)
				}
				if _, err := part.Write([]byte("uploaded-bytes")); err != nil {
					t.Fatal(err)
				}
				if err := form.Close(); err != nil {
					t.Fatal(err)
				}
				r := httptest.NewRequest(http.MethodPost, "/v1/files", &body)
				r.Header.Set("Content-Type", form.FormDataContentType())
				r.Header.Set("Authorization", "Bearer "+asyncNetworkKey)
				r.RemoteAddr = source
				return r
			}

			refused := newUpload("192.0.2.11:1234")
			caller, ok := h.asyncCaller(httptest.NewRecorder(), refused)
			if !ok {
				t.Fatal("test key was not recognised")
			}
			want := httptest.NewRecorder()
			models.WriteError(want, h.resultNetworkAdmission(refused, &caller))
			if want.Code != http.StatusForbidden {
				t.Fatalf("policy refusal is %d; want 403", want.Code)
			}
			w := httptest.NewRecorder()
			refusedUpload := newUpload("192.0.2.11:1234")
			body := &countedReads{r: refusedUpload.Body}
			refusedUpload.Body = io.NopCloser(body)
			h.UploadFile(w, refusedUpload)
			if w.Code != want.Code || w.Body.String() != want.Body.String() {
				t.Errorf("refused upload got %d %s; want %d %s", w.Code, w.Body.String(), want.Code, want.Body.String())
			}
			if body.reads != 0 {
				t.Errorf("refused upload read its body %d times; want 0", body.reads)
			}
			if h.fileStore.Count() != 0 {
				t.Error("refused upload stored a file")
			}

			w = httptest.NewRecorder()
			h.UploadFile(w, newUpload("192.0.2.10:1234"))
			if w.Code != http.StatusOK {
				t.Fatalf("allowed upload got %d: %s", w.Code, w.Body.String())
			}
			if h.fileStore.Count() != 1 {
				t.Error("allowed upload did not store the file")
			}
		})
	}
}

// With key auth off and licence auth on, no caller owns stored files, so every
// file route answers 401 and the stored file stays as it was.
func TestFileRoutesRefuseEveryCallerOnALicenceOnlyGateway(t *testing.T) {
	routes := []struct {
		name   string
		method string
		path   string
		call   func(h *Handlers) http.HandlerFunc
	}{
		{"upload", http.MethodPost, "/v1/files", func(h *Handlers) http.HandlerFunc { return h.UploadFile }},
		{"list", http.MethodGet, "/v1/files", func(h *Handlers) http.HandlerFunc { return h.ListFiles }},
		{"get", http.MethodGet, "/v1/files/f", func(h *Handlers) http.HandlerFunc { return h.GetFile }},
		{"content", http.MethodGet, "/v1/files/f/content", func(h *Handlers) http.HandlerFunc { return h.GetFileContent }},
		{"delete", http.MethodDelete, "/v1/files/f", func(h *Handlers) http.HandlerFunc { return h.DeleteFile }},
	}
	for _, route := range routes {
		t.Run(route.name, func(t *testing.T) {
			s := asyncNetworkTestServer(t, config.IPACLConfig{}, nil, nil, true)
			h := s.handlers
			// As server wiring sets up a licence-only gateway.
			h.keyStore = nil
			h.asyncKeyRequired = true
			newRequest := func(fileID string) *http.Request {
				r := httptest.NewRequest(route.method, route.path+"?file_id="+fileID, strings.NewReader("request-bytes"))
				r.RemoteAddr = "192.0.2.10:1234"
				return r
			}
			meta := h.fileStore.Upload(extractOrgID(newRequest(""), h), "a.txt", "assistants", []byte("stored-bytes"))

			w := httptest.NewRecorder()
			r := newRequest(meta.ID)
			route.call(h)(w, r)
			if w.Code != http.StatusUnauthorized {
				t.Errorf("licence-only gateway got %d %s; want 401", w.Code, w.Body.String())
			}
			if h.fileStore.Count() != 1 || h.fileStore.Get(meta.ID, extractOrgID(r, h)) == nil {
				t.Error("a refused request changed the stored files")
			}

			// Control: with no authentication at all the same list is served,
			// so the 401 above comes from the licence-only setting.
			if route.name == "list" {
				h.asyncKeyRequired = false
				w = httptest.NewRecorder()
				route.call(h)(w, newRequest(""))
				if w.Code != http.StatusOK {
					t.Errorf("gateway with no authentication got %d on list; want 200", w.Code)
				}
			}
		})
	}
}

// countedReads records how many times a request body is read.
type countedReads struct {
	r     io.Reader
	reads int
}

func (c *countedReads) Read(p []byte) (int, error) {
	c.reads++
	return c.r.Read(p)
}
