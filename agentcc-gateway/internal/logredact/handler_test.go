package logredact

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"regexp"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	keyURL      = "https://provider.invalid/v1beta/models/m:generateContent?alt=sse&key=SYNTHLRKEY001"
	sigURL      = "https://provider.invalid/container/blob?sv=2024-01-01&sig=SYNTHLRSIG002"
	userPassURL = "https://svc:SYNTHLRPASS003@provider.invalid/v1/chat"
	userOnlyURL = "https://SYNTHLRTOKEN004@provider.invalid/v1/chat"
	badEscURL   = "https://provider.invalid/v1/chat?token=SYNTHLRBADESC005&x=%zz"
	plainURL    = "https://provider.invalid/v1beta/models/m:generateContent?alt=sse"
)

var credentialURLs = []string{keyURL, sigURL, userPassURL, userOnlyURL, badEscURL}

var timeField = regexp.MustCompile(`"time":"[^"]*"`)

// pair logs the same thing through the redacting handler and through a plain
// JSON handler, and returns both outputs with the time masked.
func pair(t *testing.T, emit func(*slog.Logger)) (got, plain string) {
	t.Helper()
	var g, p bytes.Buffer
	opts := &slog.HandlerOptions{Level: slog.LevelDebug}
	emit(slog.New(NewHandler(slog.NewJSONHandler(&g, opts))))
	emit(slog.New(slog.NewJSONHandler(&p, opts)))
	mask := func(b []byte) string { return timeField.ReplaceAllString(string(b), `"time":"T"`) }
	return mask(g.Bytes()), mask(p.Bytes())
}

func assertClean(t *testing.T, out string) {
	t.Helper()
	if strings.Contains(out, "SYNTH") {
		t.Errorf("a credential reached the log:\n%s", out)
	}
	if !strings.Contains(out, "provider.invalid") {
		t.Errorf("the host was lost:\n%s", out)
	}
	for _, line := range strings.Split(strings.TrimRight(out, "\n"), "\n") {
		if !json.Valid([]byte(line)) {
			t.Errorf("not one JSON object: %s", line)
		}
	}
}

// structureOf replaces every string with "s", so two lines compare by their
// shape and key order only.
func structureOf(t *testing.T, line string) string {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(line))
	var b strings.Builder
	for {
		tok, err := dec.Token()
		if err != nil {
			break
		}
		switch v := tok.(type) {
		case string:
			b.WriteString("s ")
		default:
			fmt.Fprintf(&b, "%v ", v)
		}
	}
	return b.String()
}

type urlValuer struct{ url string }

func (u urlValuer) LogValue() slog.Value {
	return slog.GroupValue(slog.String("url", u.url), slog.Int("n", 1))
}

func TestHandlerRedactsEveryPlace(t *testing.T) {
	for _, u := range credentialURLs {
		cases := map[string]func(*slog.Logger){
			"message":   func(l *slog.Logger) { l.Info("Post " + u + ": refused") },
			"string":    func(l *slog.Logger) { l.Info("m", "base_url", u) },
			"error":     func(l *slog.Logger) { l.Error("m", "error", fmt.Errorf("Post %q: %w", u, errors.New("EOF"))) },
			"group":     func(l *slog.Logger) { l.Info("m", slog.Group("g", slog.String("url", u), slog.Int("n", 2))) },
			"nested":    func(l *slog.Logger) { l.Info("m", slog.Group("a", slog.Group("b", slog.Any("error", errors.New(u))))) },
			"inline":    func(l *slog.Logger) { l.Info("m", slog.Group("", slog.String("url", u)), "n", 1) },
			"logvaluer": func(l *slog.Logger) { l.Info("m", "up", urlValuer{u}) },
			"with":      func(l *slog.Logger) { l.With("url", u, slog.Group("g", "e", errors.New(u))).Info("m") },
			"withgroup": func(l *slog.Logger) {
				l.WithGroup("mcp").With("url", u).WithGroup("call").Warn("m", "e", errors.New(u))
			},
		}
		for name, emit := range cases {
			t.Run(name+"/"+u[:30], func(t *testing.T) {
				got, plain := pair(t, emit)
				assertClean(t, got)
				if structureOf(t, got) != structureOf(t, plain) {
					t.Errorf("shape changed:\n got:   %s\n plain: %s", got, plain)
				}
			})
		}
	}
}

func TestHandlerLeavesPlainRecordsAlone(t *testing.T) {
	emit := func(l *slog.Logger) {
		l.Info("rate limited: Post "+plainURL+": 429", "url", plainURL, "n", 3, "ok", true, "r", 0.5,
			"error", errors.New("model gpt-4o is not configured"),
			slog.Group("", slog.String("inlined", "x")), slog.Group("g", slog.Group("h", "e", fmt.Errorf("GET %s", plainURL))))
		l.With("org", "o1").WithGroup("req").Debug("bound", "id", "r-1")
	}
	got, plain := pair(t, emit)
	if got != plain {
		t.Errorf("a record with nothing to redact changed:\n got:   %s\n plain: %s", got, plain)
	}
}

func TestRedactAttrKeepsUnchangedAttr(t *testing.T) {
	for _, a := range []slog.Attr{
		slog.String("url", plainURL),
		slog.Int("n", 1),
		slog.Any("error", errors.New("no url here")),
		slog.Group("g", slog.String("url", plainURL)),
	} {
		if _, changed := redactAttr(a); changed {
			t.Errorf("%v reported as changed", a)
		}
	}
	attrs := []slog.Attr{slog.String("a", "x"), slog.Int("b", 2)}
	if out, changed := redactAttrs(attrs); changed || &out[0] != &attrs[0] {
		t.Error("an unchanged slice was copied")
	}
}

// jsonErr is an error that is also a json.Marshaler, which slog's JSON handler
// marshals instead of writing err.Error().
type jsonErr struct{ url string }

func (e jsonErr) Error() string { return "upstream " + e.url + " failed" }

func (e jsonErr) MarshalJSON() ([]byte, error) {
	// json.Marshal escapes & as \u0026: a byte search for the key would miss it.
	return json.Marshal(struct {
		Z    string   `json:"z_url"`
		A    int      `json:"a_status"`
		List []string `json:"list"`
		Big  float64  `json:"big"`
	}{e.url, 502, []string{e.url, "plain"}, 12345678901234567890})
}

func TestHandlerRedactsMarshalerErrorKeepingShape(t *testing.T) {
	for _, u := range credentialURLs {
		t.Run(u[:30], func(t *testing.T) {
			got, plain := pair(t, func(l *slog.Logger) { l.Error("m", "error", jsonErr{u}) })
			assertClean(t, got)
			if structureOf(t, got) != structureOf(t, plain) {
				t.Errorf("shape changed:\n got:   %s\n plain: %s", got, plain)
			}
			if !strings.Contains(got, `"a_status":502`) || !strings.Contains(got, `"big":12345678901234567000`) {
				t.Errorf("a number changed:\n%s", got)
			}

			var text bytes.Buffer
			slog.New(NewHandler(slog.NewTextHandler(&text, nil))).Error("m", "error", jsonErr{u})
			if strings.Contains(text.String(), "SYNTH") || !strings.Contains(text.String(), "upstream https://") {
				t.Errorf("text handler output:\n%s", text.String())
			}
		})
	}
}

type badJSONErr struct{}

func (badJSONErr) Error() string                { return "bad " + keyURL }
func (badJSONErr) MarshalJSON() ([]byte, error) { return nil, errors.New("cannot marshal " + keyURL) }

type nilPtrErr struct{ msg string }

func (e *nilPtrErr) Error() string { return e.msg }

func TestHandlerOddErrors(t *testing.T) {
	got, _ := pair(t, func(l *slog.Logger) { l.Error("m", "error", badJSONErr{}) })
	if strings.Contains(got, "SYNTH") || !strings.Contains(got, "!ERROR") {
		t.Errorf("a failing MarshalJSON:\n%s", got)
	}

	var nilErr *nilPtrErr
	got, plain := pair(t, func(l *slog.Logger) { l.Error("m", "error", nilErr) })
	if got != plain {
		t.Errorf("a nil pointer error:\n got:   %s\n plain: %s", got, plain)
	}
}

func TestRedactJSONKeepsOrderAndTypes(t *testing.T) {
	in := `{"b":"` + strings.ReplaceAll(keyURL, "&", `\u0026`) + `","a":[1,2.50,true,null,{"k":{}}],"e":[]}`
	out, err := redactJSON([]byte(in))
	if err != nil {
		t.Fatal(err)
	}
	want := `{"b":"https://provider.invalid/v1beta/models/m:generateContent?alt=sse&key=REDACTED","a":[1,2.50,true,null,{"k":{}}],"e":[]}`
	if string(out) != want {
		t.Errorf("got  %s\nwant %s", out, want)
	}
	if _, err := redactJSON([]byte(`1 2`)); err == nil {
		t.Error("two values were accepted")
	}
}

// endpoint is a fmt.Stringer that is not an error. slog's JSON handler
// marshals its exported field; the text handler writes String().
type endpoint struct{ URL string }

func (e endpoint) String() string { return "collector at " + e.URL }

// nilPtrStringer panics in String on a nil pointer.
type nilPtrStringer struct{ url string }

func (s *nilPtrStringer) String() string { return s.url }

// opaque is neither an error, a URL nor a Stringer, so it is logged as it is.
type opaque struct{ URL string }

// handlers are the two output shapes a binary installs, by name.
var handlers = map[string]func(*bytes.Buffer) slog.Handler{
	"json": func(b *bytes.Buffer) slog.Handler { return slog.NewJSONHandler(b, nil) },
	"text": func(b *bytes.Buffer) slog.Handler { return slog.NewTextHandler(b, nil) },
}

// TestHandlerRedactsURLAndStringerValues: a *url.URL, a url.URL and a
// fmt.Stringer, logged as they are, with a credential in their text, are
// written as their redacted String(), top level, in a group and through
// With, by the JSON and the text handler alike.
func TestHandlerRedactsURLAndStringerValues(t *testing.T) {
	for _, raw := range credentialURLs {
		u, err := url.Parse(raw)
		if err != nil {
			t.Fatal(err)
		}
		values := map[string]struct {
			v    any
			want string
		}{
			"url pointer": {u, models.RedactCredentials(u.String())},
			"url value":   {*u, models.RedactCredentials(u.String())},
			"stringer":    {endpoint{raw}, models.RedactCredentials("collector at " + raw)},
		}
		for vname, val := range values {
			emits := map[string]func(*slog.Logger){
				"attr":  func(l *slog.Logger) { l.Info("m", "endpoint", val.v) },
				"group": func(l *slog.Logger) { l.Info("m", slog.Group("g", slog.Any("endpoint", val.v))) },
				"with":  func(l *slog.Logger) { l.With("endpoint", val.v).Info("m") },
			}
			for ename, emit := range emits {
				for hname, newInner := range handlers {
					t.Run(vname+"/"+ename+"/"+hname+"/"+raw[:30], func(t *testing.T) {
						var got, want bytes.Buffer
						emit(slog.New(NewHandler(newInner(&got))))
						// The same record with the redacted text logged as a string.
						switch ename {
						case "attr":
							slog.New(newInner(&want)).Info("m", "endpoint", val.want)
						case "group":
							slog.New(newInner(&want)).Info("m", slog.Group("g", slog.String("endpoint", val.want)))
						case "with":
							slog.New(newInner(&want)).With("endpoint", val.want).Info("m")
						}
						g, w := maskTime(got.String()), maskTime(want.String())
						if strings.Contains(g, "SYNTH") {
							t.Errorf("a credential reached the log:\n%s", g)
						}
						if g != w {
							t.Errorf("not written as the redacted String():\n got:  %s\n want: %s", g, w)
						}
					})
				}
			}
		}
	}
}

// TestHandlerLeavesPlainURLAndOtherValuesAlone: a URL or Stringer with no
// credential, a non-Stringer value (even one holding a credential), and a nil
// URL or nil-pointer Stringer are written exactly as the inner handler would.
func TestHandlerLeavesPlainURLAndOtherValuesAlone(t *testing.T) {
	plain, err := url.Parse(plainURL)
	if err != nil {
		t.Fatal(err)
	}
	var nilURL *url.URL
	var nilStringer *nilPtrStringer
	for name, v := range map[string]any{
		"plain url pointer":    plain,
		"plain url value":      *plain,
		"plain stringer":       endpoint{plainURL},
		"no url stringer":      endpoint{"localhost:4317"},
		"non-stringer struct":  opaque{keyURL},
		"map":                  map[string]string{"u": keyURL},
		"nil url":              nilURL,
		"nil-pointer stringer": nilStringer,
	} {
		for hname, newInner := range handlers {
			t.Run(name+"/"+hname, func(t *testing.T) {
				var got, want bytes.Buffer
				slog.New(NewHandler(newInner(&got))).Info("m", "v", v)
				slog.New(newInner(&want)).Info("m", "v", v)
				if g, w := maskTime(got.String()), maskTime(want.String()); g != w {
					t.Errorf("changed:\n got:  %s\n want: %s", g, w)
				}
			})
		}
		if _, changed := redactAttr(slog.Any("v", v)); changed {
			t.Errorf("%s reported as changed", name)
		}
	}
}

var textTimeField = regexp.MustCompile(`time=\S+`)

func maskTime(s string) string {
	return textTimeField.ReplaceAllString(timeField.ReplaceAllString(s, `"time":"T"`), "time=T")
}
