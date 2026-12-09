package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"
)

// The gateway's own log stream is the third place a credential URL reaches
// (after the caller's error body and the request log): about twenty slog sites
// log a raw upstream error, and an upstream error from an HTTP call is a
// *url.Error carrying the whole URL it tried. These tests log through the
// handler initLogger really installs, on a redirected os.Stdout, and look at
// the bytes the operator would see.

// logCredentialForm is one way a credential rides in a URL. Every secret is
// synthetic and every host is provider.invalid.
type logCredentialForm struct {
	name   string
	url    string
	secret string
	// strippedByHTTPClient is set when net/http itself already hides the
	// secret in the *url.Error it returns (it strips a userinfo password).
	strippedByHTTPClient bool
}

func logCredentialForms() []logCredentialForm {
	return []logCredentialForm{
		{name: "key query", url: "https://provider.invalid/v1beta/models/m:generateContent?alt=sse&key=SYNTHLOGKEY001", secret: "SYNTHLOGKEY001"},
		{name: "sig query", url: "https://provider.invalid/container/blob?sv=2024-01-01&sig=SYNTHLOGSIG002", secret: "SYNTHLOGSIG002"},
		{name: "api_key query", url: "https://provider.invalid/v1/chat?api_key=SYNTHLOGAPIKEY003", secret: "SYNTHLOGAPIKEY003"},
		{name: "access_token query", url: "https://provider.invalid/v1/models?access_token=SYNTHLOGACCESS004", secret: "SYNTHLOGACCESS004"},
		{name: "user and password", url: "https://svc:SYNTHLOGPASS005@provider.invalid/v1/chat", secret: "SYNTHLOGPASS005", strippedByHTTPClient: true},
		{name: "user only token", url: "https://SYNTHLOGTOKEN006@provider.invalid/v1/chat", secret: "SYNTHLOGTOKEN006"},
		{name: "bad escape query", url: "https://provider.invalid/v1/chat?token=SYNTHLOGBADESC007&x=%zz", secret: "SYNTHLOGBADESC007"},
	}
}

// captureInstalledLogger installs the gateway's real logger (initLogger) on a
// temporary file standing in for os.Stdout, runs emit, and returns every byte
// the handler wrote. os.Stdout, the slog default and the standard log
// package's output and flags are restored when the test ends.
func captureInstalledLogger(t *testing.T, level string, emit func()) []byte {
	t.Helper()
	prevDefault := slog.Default()
	prevStdout := os.Stdout
	prevLogWriter := log.Writer()
	prevLogFlags := log.Flags()
	prevLogPrefix := log.Prefix()

	f, err := os.Create(filepath.Join(t.TempDir(), "stdout.log"))
	if err != nil {
		t.Fatal(err)
	}
	restored := false
	restore := func() {
		if restored {
			return
		}
		restored = true
		os.Stdout = prevStdout
		slog.SetDefault(prevDefault)
		// SetDefault with the built-in handler does not undo the bridge a
		// custom handler installed on the log package.
		log.SetOutput(prevLogWriter)
		log.SetFlags(prevLogFlags)
		log.SetPrefix(prevLogPrefix)
	}
	t.Cleanup(func() {
		restore()
		_ = f.Close()
	})

	os.Stdout = f
	initLogger(level)
	// The handler holds the file now; give os.Stdout back to the test runner.
	os.Stdout = prevStdout

	emit()

	restore()
	if err := f.Sync(); err != nil {
		t.Fatal(err)
	}
	out, err := os.ReadFile(f.Name())
	if err != nil {
		t.Fatal(err)
	}
	return out
}

// logLines decodes every line as one JSON object; the installed handler must
// keep writing one JSON object per line.
func logLines(t *testing.T, out []byte) []map[string]any {
	t.Helper()
	var recs []map[string]any
	for _, line := range bytes.Split(bytes.TrimRight(out, "\n"), []byte("\n")) {
		if len(line) == 0 {
			continue
		}
		var rec map[string]any
		if err := json.Unmarshal(line, &rec); err != nil {
			t.Fatalf("a log line is not one JSON object (%v):\n%s", err, line)
		}
		recs = append(recs, rec)
	}
	return recs
}

// recordLine returns the raw line whose msg starts with marker.
func recordLine(t *testing.T, out []byte, marker string) []byte {
	t.Helper()
	logLines(t, out)
	for _, line := range bytes.Split(out, []byte("\n")) {
		var rec map[string]any
		if json.Unmarshal(line, &rec) != nil {
			continue
		}
		if msg, _ := rec["msg"].(string); strings.HasPrefix(msg, marker) {
			return line
		}
	}
	t.Fatalf("no record whose msg starts with %q in:\n%s", marker, out)
	return nil
}

// assertNoSecret is the RED assertion: the record was written, it still names
// the host (which is diagnostic, not secret), and no synthetic credential is
// anywhere in the bytes.
func assertNoSecret(t *testing.T, out []byte, marker, secret string) {
	t.Helper()
	line := recordLine(t, out, marker)
	if !bytes.Contains(line, []byte("provider.invalid")) {
		t.Errorf("the record lost the host, which is diagnostic, not secret:\n%s", line)
	}
	if bytes.Contains(out, []byte(secret)) || bytes.Contains(out, []byte("SYNTH")) {
		t.Errorf("credential %s reached stdout:\n%s", secret, out)
	}
}

// failingDialClient fails every request at the dial, so the error is the
// *url.Error net/http builds, without any network.
func failingDialClient() *http.Client {
	return &http.Client{Transport: &http.Transport{
		Proxy: nil,
		DialContext: func(context.Context, string, string) (net.Conn, error) {
			return nil, errors.New("dial refused by the test")
		},
	}}
}

func TestStdoutLogRedactsCredentialURLs(t *testing.T) {
	for _, form := range logCredentialForms() {
		t.Run("message/"+form.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "debug", func() {
				slog.Warn("case-msg: Post " + form.url + ": dial tcp: connection refused")
			})
			assertNoSecret(t, out, "case-msg:", form.secret)
		})

		t.Run("string attr/"+form.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "debug", func() {
				slog.Info("case-string-attr", "provider", "p1", "base_url", form.url, "status", 502)
			})
			assertNoSecret(t, out, "case-string-attr", form.secret)
		})

		t.Run("wrapped error attr/"+form.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "debug", func() {
				err := fmt.Errorf("provider p1: %w", fmt.Errorf("Post %q: %w", form.url, io.ErrUnexpectedEOF))
				slog.Error("case-wrapped-error", "error", err)
			})
			assertNoSecret(t, out, "case-wrapped-error", form.secret)
		})

		if !form.strippedByHTTPClient {
			t.Run("url error attr/"+form.name, func(t *testing.T) {
				resp, reqErr := failingDialClient().Get(form.url)
				if resp != nil {
					_ = resp.Body.Close()
				}
				if reqErr == nil {
					t.Fatal("the request did not fail")
				}
				out := captureInstalledLogger(t, "debug", func() {
					slog.Error("case-url-error", "error", reqErr)
				})
				assertNoSecret(t, out, "case-url-error", form.secret)
			})
		}

		t.Run("group/"+form.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "debug", func() {
				slog.Debug("case-group",
					slog.Group("upstream",
						slog.String("url", form.url),
						slog.Any("error", fmt.Errorf("GET %s: timeout", form.url)),
						slog.Int("attempt", 2),
					))
			})
			assertNoSecret(t, out, "case-group", form.secret)
		})

		t.Run("nested group/"+form.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "debug", func() {
				slog.Info("case-nested-group",
					slog.Group("outer",
						slog.String("route", "chat"),
						slog.Group("inner",
							slog.String("url", form.url),
							slog.Any("error", errors.New("upstream "+form.url+" said 401")),
						)))
			})
			assertNoSecret(t, out, "case-nested-group", form.secret)
		})

		t.Run("bound with With/"+form.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "debug", func() {
				l := slog.Default().With("base_url", form.url, slog.Any("last_error", errors.New("dial "+form.url)))
				l.Info("case-with", "status", 503)
			})
			assertNoSecret(t, out, "case-with", form.secret)
		})

		t.Run("bound with WithGroup/"+form.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "debug", func() {
				l := slog.Default().WithGroup("mcp").With("server_url", form.url).WithGroup("call")
				l.Warn("case-with-group", "error", fmt.Errorf("POST %s: EOF", form.url), "tool", "search")
			})
			assertNoSecret(t, out, "case-with-group", form.secret)
		})

		t.Run("std log bridge/"+form.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "info", func() {
				log.Printf("case-stdlog: http: proxy error: dial %s failed", form.url)
			})
			assertNoSecret(t, out, "case-stdlog:", form.secret)
		})
	}
}

// --- controls: must pass before and after the redacting handler ---

var timeField = regexp.MustCompile(`^\{"time":"[^"]*",`)

// emitPlainControls logs records with nothing secret in them: no URL, and a
// URL without credentials.
func emitPlainControls(l *slog.Logger) {
	plainURL := "https://provider.invalid/v1beta/models/m:generateContent?alt=sse"
	l.Info("control-plain: provider error (HTTP 429): rate limit reached, retry in 30s",
		"provider", "p1", "status", 429, "retry", true, "ratio", 0.25, "elapsed", 1500*time.Millisecond)
	l.Warn("control-url: Post "+plainURL+": connection refused",
		"base_url", plainURL, "error", fmt.Errorf("Post %q: %w", plainURL, io.ErrUnexpectedEOF))
	l.Debug("control-group",
		slog.Group("upstream", slog.String("url", plainURL), slog.Int("attempt", 2),
			slog.Group("inner", slog.Bool("ok", false), slog.Any("error", errors.New("model gpt-4o is not configured")))))
	l.With("org", "o1").WithGroup("req").Error("control-bound", "id", "r-1", "n", 3)
}

func TestStdoutLogPlainValuesUnchanged(t *testing.T) {
	out := captureInstalledLogger(t, "debug", func() { emitPlainControls(slog.Default()) })

	var ref bytes.Buffer
	emitPlainControls(slog.New(slog.NewJSONHandler(&ref, &slog.HandlerOptions{Level: slog.LevelDebug})))

	got := bytes.Split(bytes.TrimRight(out, "\n"), []byte("\n"))
	want := bytes.Split(bytes.TrimRight(ref.Bytes(), "\n"), []byte("\n"))
	if len(got) != len(want) {
		t.Fatalf("%d lines, want %d:\n%s", len(got), len(want), out)
	}
	for i := range want {
		g := timeField.ReplaceAll(got[i], []byte(`{"time":"T",`))
		w := timeField.ReplaceAll(want[i], []byte(`{"time":"T",`))
		if !bytes.Equal(g, w) {
			t.Errorf("line %d changed:\n got:  %s\n want: %s", i, g, w)
		}
	}

	// The std log bridge: a plain line keeps its text as the msg.
	out = captureInstalledLogger(t, "info", func() {
		log.Printf("control-stdlog: dial https://provider.invalid/v1?alt=sse failed")
	})
	recs := logLines(t, out)
	if len(recs) != 1 || recs[0]["msg"] != "control-stdlog: dial https://provider.invalid/v1?alt=sse failed" || recs[0]["level"] != "INFO" {
		t.Errorf("the bridged line changed:\n%s", out)
	}
}

// shapeOf renders one JSON value's shape with object keys in their written
// order: {k:type,...}. Strings, numbers and bools keep their JSON types.
func shapeOf(dec *json.Decoder) (string, error) {
	tok, err := dec.Token()
	if err != nil {
		return "", err
	}
	switch v := tok.(type) {
	case json.Delim:
		switch v {
		case '{':
			var parts []string
			for dec.More() {
				k, err := dec.Token()
				if err != nil {
					return "", err
				}
				s, err := shapeOf(dec)
				if err != nil {
					return "", err
				}
				parts = append(parts, fmt.Sprint(k)+":"+s)
			}
			if _, err := dec.Token(); err != nil {
				return "", err
			}
			return "{" + strings.Join(parts, ",") + "}", nil
		case '[':
			var parts []string
			for dec.More() {
				s, err := shapeOf(dec)
				if err != nil {
					return "", err
				}
				parts = append(parts, s)
			}
			if _, err := dec.Token(); err != nil {
				return "", err
			}
			return "[" + strings.Join(parts, ",") + "]", nil
		}
	case string:
		return "string", nil
	case json.Number:
		return "number", nil
	case bool:
		return "bool", nil
	case nil:
		return "null", nil
	}
	return "", fmt.Errorf("unexpected token %v", tok)
}

func lineShape(t *testing.T, line []byte) string {
	t.Helper()
	dec := json.NewDecoder(bytes.NewReader(line))
	dec.UseNumber()
	s, err := shapeOf(dec)
	if err != nil {
		t.Fatalf("decode %s: %v", line, err)
	}
	return s
}

// The shape of a record (level, msg, keys in order, nested group objects,
// JSON types) is unchanged, with and without a credential in the values.
func TestStdoutLogShapeUnchanged(t *testing.T) {
	cred := "https://svc:SYNTHLOGSHAPE008@provider.invalid/v1?key=SYNTHLOGSHAPE009"
	plain := "https://provider.invalid/v1?alt=sse"
	for _, tc := range []struct {
		name string
		url  string
	}{{"plain url", plain}, {"credential url", cred}} {
		t.Run(tc.name, func(t *testing.T) {
			out := captureInstalledLogger(t, "debug", func() {
				slog.Default().With("org", "o1", "attempt", 1).WithGroup("req").Warn("shape-check "+tc.url,
					"url", tc.url,
					"status", 502,
					"retry", true,
					"ratio", 0.5,
					"error", errors.New("Post "+tc.url+": EOF"),
					slog.Group("upstream",
						slog.String("base_url", tc.url),
						slog.Int64("latency_ms", 12),
						slog.Group("inner", slog.Bool("ok", false), slog.Any("error", fmt.Errorf("GET %s: %w", tc.url, io.EOF)))),
				)
			})
			line := recordLine(t, out, "shape-check ")
			const want = "{time:string,level:string,msg:string,org:string,attempt:number," +
				"req:{url:string,status:number,retry:bool,ratio:number,error:string," +
				"upstream:{base_url:string,latency_ms:number,inner:{ok:bool,error:string}}}}"
			if got := lineShape(t, line); got != want {
				t.Errorf("shape changed:\n got:  %s\n want: %s", got, want)
			}
			var rec map[string]any
			if err := json.Unmarshal(line, &rec); err != nil {
				t.Fatal(err)
			}
			if rec["level"] != "WARN" {
				t.Errorf("level = %v, want WARN", rec["level"])
			}
			if msg, _ := rec["msg"].(string); !strings.HasPrefix(msg, "shape-check https://") || !strings.Contains(msg, "provider.invalid/v1") {
				t.Errorf("msg = %q", msg)
			}
			req, _ := rec["req"].(map[string]any)
			if req["status"] != float64(502) || req["retry"] != true || req["ratio"] != 0.5 {
				t.Errorf("typed values changed: %v", req)
			}
		})
	}

	// Levels the installed handler filters still filter: debug is dropped at info.
	out := captureInstalledLogger(t, "info", func() {
		slog.Debug("shape-dropped", "url", plain)
		slog.Info("shape-kept", "url", plain)
	})
	recs := logLines(t, out)
	if len(recs) != 1 || recs[0]["msg"] != "shape-kept" || recs[0]["level"] != "INFO" {
		t.Errorf("level filtering changed:\n%s", out)
	}
}
