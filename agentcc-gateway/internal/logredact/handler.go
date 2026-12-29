// Package logredact keeps credentials in URLs out of the gateway's own logs.
//
// An upstream error from an HTTP call is a *url.Error carrying the whole URL
// it tried, and many log sites log such an error as it is. NewHandler wraps
// the handler a binary installs, so every record, whichever site wrote it,
// passes through models.RedactCredentials before it is written.
package logredact

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/url"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// NewHandler returns a handler that removes credentials from every URL in a
// record's message and in its string, error, URL and fmt.Stringer values, at
// any group depth, then passes the record to inner. A value with no URL in it
// reaches inner as it was, so the output for it is unchanged.
func NewHandler(inner slog.Handler) slog.Handler {
	return &handler{inner: inner}
}

type handler struct {
	inner slog.Handler
}

func (h *handler) Enabled(ctx context.Context, level slog.Level) bool {
	return h.inner.Enabled(ctx, level)
}

func (h *handler) Handle(ctx context.Context, r slog.Record) error {
	msg := models.RedactCredentials(r.Message)
	changed := msg != r.Message

	var buf [8]slog.Attr
	attrs := buf[:0]
	r.Attrs(func(a slog.Attr) bool {
		ra, c := redactAttr(a)
		changed = changed || c
		attrs = append(attrs, ra)
		return true
	})
	if !changed {
		return h.inner.Handle(ctx, r)
	}
	nr := slog.NewRecord(r.Time, r.Level, msg, r.PC)
	nr.AddAttrs(attrs...)
	return h.inner.Handle(ctx, nr)
}

func (h *handler) WithAttrs(attrs []slog.Attr) slog.Handler {
	out, _ := redactAttrs(attrs)
	return &handler{inner: h.inner.WithAttrs(out)}
}

func (h *handler) WithGroup(name string) slog.Handler {
	return &handler{inner: h.inner.WithGroup(name)}
}

// redactAttrs returns attrs itself when nothing in it changed.
func redactAttrs(attrs []slog.Attr) ([]slog.Attr, bool) {
	var out []slog.Attr
	for i, a := range attrs {
		ra, c := redactAttr(a)
		if c && out == nil {
			out = make([]slog.Attr, len(attrs))
			copy(out, attrs[:i])
		}
		if out != nil {
			out[i] = ra
		}
	}
	if out == nil {
		return attrs, false
	}
	return out, true
}

// redactAttr returns a, and false, when nothing in it changed. A LogValuer is
// resolved here, once, so inner sees the value that was redacted.
func redactAttr(a slog.Attr) (slog.Attr, bool) {
	resolved := a.Value.Kind() == slog.KindLogValuer
	v := a.Value.Resolve()
	switch v.Kind() {
	case slog.KindString:
		s := v.String()
		if r := models.RedactCredentials(s); r != s {
			return slog.String(a.Key, r), true
		}
	case slog.KindGroup:
		// The key is kept, so an empty-key group is still inlined.
		if group, c := redactAttrs(v.Group()); c {
			return slog.Attr{Key: a.Key, Value: slog.GroupValue(group...)}, true
		}
	case slog.KindAny:
		if rv, c := redactAny(v.Any()); c {
			return slog.Attr{Key: a.Key, Value: rv}, true
		}
	}
	if resolved {
		return slog.Attr{Key: a.Key, Value: v}, true
	}
	return a, false
}

// redactAny redacts an error, a URL or a fmt.Stringer value; any other value
// reaches inner as it was.
//
// slog's JSON handler writes an error as the JSON string err.Error(), unless
// the error is also a json.Marshaler, which it marshals. The replacement is
// written in the same shape: a string for the first, an error that marshals
// to the redacted JSON for the second.
//
// A URL (its query, at least) and a Stringer are written as JSON of their
// fields, or as their String() by a text handler, so either can carry the
// credential String() shows. One whose String() has a credential in it is
// written as the redacted String(); one with none is left alone.
func redactAny(x any) (slog.Value, bool) {
	switch v := x.(type) {
	case error:
		return redactError(x, v)
	case *url.URL:
		if v == nil {
			return slog.Value{}, false
		}
		return redactStringer(v)
	case url.URL:
		return redactStringer(&v)
	case fmt.Stringer:
		return redactStringer(v)
	}
	return slog.Value{}, false
}

// redactStringer gives the redacted String() as a string value, when it
// differs from String().
func redactStringer(s fmt.Stringer) (slog.Value, bool) {
	text, ok := stringerText(s)
	if !ok {
		// String() panicked (a nil pointer, say); inner reports it as it would.
		return slog.Value{}, false
	}
	if r := models.RedactCredentials(text); r != text {
		return slog.StringValue(r), true
	}
	return slog.Value{}, false
}

func stringerText(s fmt.Stringer) (text string, ok bool) {
	defer func() {
		if recover() != nil {
			text, ok = "", false
		}
	}()
	return s.String(), true
}

func redactError(x any, err error) (slog.Value, bool) {
	text, ok := errorText(err)
	if !ok {
		// Error() panicked (a nil pointer, say); inner reports it as it would.
		return slog.Value{}, false
	}
	redactedText := models.RedactCredentials(text)
	m, ok := x.(json.Marshaler)
	if !ok {
		if redactedText == text {
			return slog.Value{}, false
		}
		return slog.StringValue(redactedText), true
	}
	return slog.AnyValue(newMarshalerError(m, redactedText)), true
}

func errorText(err error) (text string, ok bool) {
	defer func() {
		if recover() != nil {
			text, ok = "", false
		}
	}()
	return err.Error(), true
}

// marshalerError stands in for an error that is also a json.Marshaler. No
// such error type exists in this module; one may come from a dependency.
// It is always swapped in, because a credential can hide behind a JSON
// escape that a byte search would miss. Error gives the redacted text, for a
// handler that writes an error as text; MarshalJSON gives the original JSON
// with every string in it redacted, keys and order kept.
type marshalerError struct {
	text   string
	json   []byte
	errMsg string
}

func newMarshalerError(m json.Marshaler, redactedText string) *marshalerError {
	e := &marshalerError{text: redactedText}
	b, err := marshalJSON(m)
	if err == nil {
		b, err = redactJSON(b)
	}
	if err != nil {
		// The marshal error may quote the value; it is redacted too.
		e.errMsg = models.RedactCredentials(err.Error())
		return e
	}
	e.json = b
	return e
}

func marshalJSON(m json.Marshaler) (b []byte, err error) {
	defer func() {
		if r := recover(); r != nil {
			b, err = nil, errors.New("logredact: MarshalJSON panicked")
		}
	}()
	return m.MarshalJSON()
}

func (e *marshalerError) Error() string { return e.text }

func (e *marshalerError) MarshalJSON() ([]byte, error) {
	if e.errMsg != "" {
		return nil, errors.New(e.errMsg)
	}
	return e.json, nil
}

// redactJSON rewrites one JSON value token by token, redacting every string
// and keeping object keys in their order and numbers as written.
func redactJSON(in []byte) ([]byte, error) {
	dec := json.NewDecoder(bytes.NewReader(in))
	dec.UseNumber()
	var out bytes.Buffer
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false)

	type frame struct {
		object bool
		n      int
	}
	var stack []frame
	separate := func() {
		if len(stack) == 0 {
			return
		}
		top := &stack[len(stack)-1]
		switch {
		case top.object && top.n%2 == 1:
			out.WriteByte(':')
		case top.n > 0:
			out.WriteByte(',')
		}
		top.n++
	}

	values := 0
	for {
		tok, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
		if len(stack) == 0 {
			if values++; values > 1 {
				return nil, errors.New("logredact: MarshalJSON wrote more than one value")
			}
		}
		switch t := tok.(type) {
		case json.Delim:
			switch t {
			case '{', '[':
				separate()
				out.WriteByte(byte(t))
				stack = append(stack, frame{object: t == '{'})
			default:
				out.WriteByte(byte(t))
				stack = stack[:len(stack)-1]
			}
		case string:
			separate()
			if err := enc.Encode(models.RedactCredentials(t)); err != nil {
				return nil, err
			}
			out.Truncate(out.Len() - 1) // Encode ends with a newline.
		case json.Number:
			separate()
			out.WriteString(t.String())
		case bool:
			separate()
			if t {
				out.WriteString("true")
			} else {
				out.WriteString("false")
			}
		case nil:
			separate()
			out.WriteString("null")
		}
	}
	if values == 0 {
		return nil, errors.New("logredact: MarshalJSON wrote no value")
	}
	return out.Bytes(), nil
}
