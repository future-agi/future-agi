package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"reflect"
	"strconv"
	"strings"
	"time"

	"github.com/future-agi/future-agi/fi-collector/exporter/trajectdbexporter"
	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

const (
	maxResponseBytes  = 512 << 20
	sourceReadTimeout = 35 * time.Second
	sourceEnvPrefix   = "FI_OBSERVED_BACKFILL_"
)

// sourceConfigFromEnv is where the spans are read: the collector's own
// FI_TRAJECTDB_* settings, with any FI_OBSERVED_BACKFILL_TRAJECTDB_* one laid
// over them, e.g. a key that may only read. A URL of its own takes none of the
// collector's settings, so the collector's key is never sent to another server.
func sourceConfigFromEnv(getenv func(string) string) (tdbwriter.Config, error) {
	own, err := tdbwriter.Config{}.WithEnv(func(key string) string {
		return getenv(sourceEnvPrefix + strings.TrimPrefix(key, "FI_"))
	})
	if err != nil {
		return own, errors.New("invalid " + sourceEnvPrefix + "TRAJECTDB_* setting")
	}
	if own.URL == "" {
		shared, err := tdbwriter.Config{}.WithEnv(getenv)
		if err != nil {
			return shared, err
		}
		if own.APIKey != "" || own.APIKeyFile != "" {
			shared.APIKey, shared.APIKeyFile = own.APIKey, own.APIKeyFile
		}
		if own.CACertFile != "" {
			shared.CACertFile = own.CACertFile
		}
		if own.Database != "" {
			shared.Database = own.Database
		}
		shared.AllowInsecureHTTP = shared.AllowInsecureHTTP || own.AllowInsecureHTTP
		own = shared
	}
	if own.URL == "" {
		return own, errors.New("FI_TRAJECTDB_URL or " + sourceEnvPrefix + "TRAJECTDB_URL is required")
	}
	return own, nil
}

// sourceReader only reads: it sends no statement but the SELECT below.
type sourceReader struct {
	url, database string
	client        *tdbwriter.Client
}

func newSourceReader(cfg tdbwriter.Config) (*sourceReader, error) {
	if cfg.Database == "" {
		cfg.Database = "default"
	}
	cfg.RequestTimeout = sourceReadTimeout
	client, err := tdbwriter.NewClient(cfg)
	if err != nil {
		return nil, err
	}
	return &sourceReader{url: cfg.URL, database: cfg.Database, client: client}, nil
}

// spanKey is a span's identity within its project.
type spanKey struct{ Trace, Span string }

func (k spanKey) after(other spanKey) bool {
	if k.Trace != other.Trace {
		return k.Trace > other.Trace
	}
	return k.Span > other.Span
}

func rowKey(row map[string]any) spanKey {
	trace, _ := row["trace_id"].(string)
	span, _ := row["id"].(string)
	return spanKey{Trace: trace, Span: span}
}

// pageQuery reads the next spans of one hour. TrajectDB answers with the latest
// version of each span and leaves deleted ones out.
const pageQuery = `SELECT project_id, org_id, trace_id, span_id, start_ns, model, attributes, attributes_extra, resource_attrs
FROM spans
WHERE project_id = {project:String} AND start_ns >= {start:Int64} AND start_ns < {end:Int64}
  AND (trace_id, span_id) > ({trace:String}, {span:String})
ORDER BY trace_id, span_id LIMIT {limit:UInt32}
FORMAT JSONEachRow`

// page returns up to size spans of project that started in hour, after the
// given one, as the rows the live extractor takes. A span that cannot be read
// exactly fails the page.
func (s *sourceReader) page(ctx context.Context, project string, hour time.Time, after spanKey, size int) ([]map[string]any, error) {
	body, err := s.client.Query(ctx, pageQuery, map[string]string{
		"project": project,
		"start":   strconv.FormatInt(hour.UnixNano(), 10), "end": strconv.FormatInt(hour.Add(time.Hour).UnixNano(), 10),
		"trace": tdbwriter.StringValue(after.Trace), "span": tdbwriter.StringValue(after.Span),
		"limit": strconv.Itoa(size),
	}, maxResponseBytes)
	if err != nil {
		return nil, sourceFailure(err)
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	var rows []map[string]any
	for previous := after; ; {
		var stored storedSpan
		if err := decoder.Decode(&stored); errors.Is(err, io.EOF) {
			return rows, nil
		} else if err != nil {
			return nil, errors.New("source SELECT returned malformed or truncated JSON")
		}
		if len(rows) == size {
			return nil, errors.New("source page exceeded the requested size")
		}
		row, err := stored.row()
		if err != nil {
			return nil, err
		}
		key := rowKey(row)
		if !key.after(previous) {
			return nil, errors.New("source page is not strictly ordered")
		}
		previous = key
		rows = append(rows, row)
	}
}

// sourceFailure is err without the server's text, which can quote source
// values, and without the endpoint.
func sourceFailure(err error) error {
	var refused *tdbwriter.StatusError
	switch {
	case tdbwriter.TableMissing(err):
		return errors.New("source TrajectDB has no spans table; apply its schema")
	case errors.As(err, &refused):
		return fmt.Errorf("source SELECT failed (HTTP %d, class %q); inspect the server's logs", refused.Status, refused.Class)
	}
	return errors.New("source SELECT failed or its response was incomplete or over 512 MiB; if it repeats, lower --page-size")
}

// storedSpan is a span as TrajectDB returns it. The attributes column holds the
// span's string, number and boolean attributes with their types, and also the
// resource's attributes, the scalars of attributes_extra and the columns the
// table adds to TrajectDB's own.
type storedSpan struct {
	ProjectID     string         `json:"project_id"`
	OrgID         *string        `json:"org_id"`
	TraceID       string         `json:"trace_id"`
	SpanID        string         `json:"span_id"`
	StartNs       json.Number    `json:"start_ns"`
	Model         *string        `json:"model"`
	Attributes    map[string]any `json:"attributes"`
	Extra         *string        `json:"attributes_extra"`
	ResourceAttrs *string        `json:"resource_attrs"`
}

// stampedNames are the columns the collector fills that an attribute may share a
// name with, so a value under one of them is most likely the column's.
var stampedNames = map[string]bool{"service_name": true, "environment": true, "release": true}

// row is the span as the collector wrote it, as far as the observed catalog
// reads it. Two attributes cannot be told from something else and are left out:
// one with a name in stampedNames, and one that equals a resource attribute.
func (s storedSpan) row() (map[string]any, error) {
	if s.TraceID == "" || s.SpanID == "" {
		return nil, errors.New("source span has no trace or span id")
	}
	startNs, err := s.StartNs.Int64()
	if err != nil || startNs <= 0 {
		return nil, errors.New("invalid source timestamp")
	}
	if s.Attributes == nil {
		return nil, errors.New("source span has no attributes map")
	}
	extra, err := jsonObject(s.Extra)
	if err != nil {
		return nil, err
	}
	resource, err := jsonObject(s.ResourceAttrs)
	if err != nil {
		return nil, err
	}
	texts, numbers, booleans := map[string]string{}, map[string]float64{}, map[string]uint8{}
	overflow := make(map[string]any, len(extra))
	for name, value := range extra {
		overflow[name] = value
	}
	for name, value := range s.Attributes {
		if trajectdbexporter.ReservedName(name) || stampedNames[name] {
			continue
		}
		if _, ok := extra[name]; ok {
			continue
		}
		if sent, ok := resource[name]; ok && sameValue(sent, value) {
			continue
		}
		switch value := value.(type) {
		case string:
			texts[name] = value
		case bool:
			booleans[name] = 0
			if value {
				booleans[name] = 1
			}
		case json.Number:
			number, err := value.Float64()
			if err != nil {
				return nil, errors.New("source attribute is not a finite number")
			}
			numbers[name] = number
		default: // an array or object, from a writer that sends no attributes_extra
			overflow[name] = value
		}
	}
	row := map[string]any{
		"project_id": s.ProjectID, "org_id": "", "trace_id": s.TraceID, "id": s.SpanID,
		"start_time":   time.Unix(0, startNs).UTC().Format(observedcatalog.TimeLayout),
		"attrs_string": texts, "attrs_number": numbers, "attrs_bool": booleans, "attributes_extra": overflow,
	}
	if s.OrgID != nil {
		row["org_id"] = *s.OrgID
	}
	if s.Model != nil {
		row["model"] = *s.Model
	}
	return row, nil
}

func sameValue(a, b any) bool {
	left, isNumber := a.(json.Number)
	right, alsoNumber := b.(json.Number)
	if isNumber && alsoNumber {
		x, errX := left.Float64()
		y, errY := right.Float64()
		return errX == nil && errY == nil && x == y
	}
	return reflect.DeepEqual(a, b)
}

// jsonObject reads a column that holds a JSON object as text, empty for none.
func jsonObject(text *string) (map[string]any, error) {
	if text == nil || *text == "" {
		return nil, nil
	}
	decoder := json.NewDecoder(strings.NewReader(*text))
	decoder.UseNumber()
	var object map[string]any
	if err := decoder.Decode(&object); err != nil || object == nil {
		return nil, errors.New("invalid source JSON object")
	}
	if _, err := decoder.Token(); !errors.Is(err, io.EOF) {
		return nil, errors.New("trailing text after a source JSON object")
	}
	return object, nil
}
