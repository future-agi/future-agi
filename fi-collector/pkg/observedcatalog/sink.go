package observedcatalog

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

// TrajectDBConfig is where the index is written. Timeout bounds one insert.
type TrajectDBConfig struct {
	URL               string        `yaml:"url"`
	APIKey            string        `yaml:"api_key"`
	APIKeyFile        string        `yaml:"api_key_file"`
	CACertFile        string        `yaml:"ca_cert_file"`
	AllowInsecureHTTP bool          `yaml:"allow_insecure_http"`
	Database          string        `yaml:"database"`
	Timeout           time.Duration `yaml:"timeout"`
}

const maxRequestTimeout = 30 * time.Second

// TrajectDBSink writes observations to KeyTable and ValueTable.
type TrajectDBSink struct {
	client  *tdbwriter.Client
	timeout time.Duration
}

func NewTrajectDBSink(cfg TrajectDBConfig) (*TrajectDBSink, error) {
	if cfg.Timeout == 0 {
		cfg.Timeout = 10 * time.Second
	}
	if cfg.Timeout < 0 || cfg.Timeout > maxRequestTimeout {
		return nil, errors.New("observedcatalog: invalid TrajectDB timeout")
	}
	client, err := tdbwriter.NewClient(tdbwriter.Config{
		URL: cfg.URL, APIKey: cfg.APIKey, APIKeyFile: cfg.APIKeyFile, CACertFile: cfg.CACertFile,
		AllowInsecureHTTP: cfg.AllowInsecureHTTP, Database: cfg.Database, RequestTimeout: cfg.Timeout,
	})
	if err != nil {
		return nil, fmt.Errorf("observedcatalog: %w", err)
	}
	return &TrajectDBSink{client: client, timeout: cfg.Timeout}, nil
}

// Insert writes keys before values and returns nil only when TrajectDB
// confirmed every row. It does not retry: the caller keeps the batch and sends
// it again, and rows stored twice are the same observations to a reader.
func (s *TrajectDBSink) Insert(ctx context.Context, batch Batch) error {
	chunks, err := Chunk(batch)
	if err != nil {
		return err
	}
	for _, chunk := range chunks {
		if err := insertRows(ctx, s, KeyTable, chunk.Keys); err != nil {
			return err
		}
		if err := insertRows(ctx, s, ValueTable, chunk.Values); err != nil {
			return err
		}
	}
	return nil
}

// Publish makes the sink the spool's publisher in direct mode: replay keeps a
// spool record until both index writes are confirmed, as the Kafka consumer
// commits an offset only after them.
func (s *TrajectDBSink) Publish(ctx context.Context, batch Batch) error {
	return s.Insert(ctx, batch)
}

func insertRows[Row KeyRow | ValueRow](ctx context.Context, s *TrajectDBSink, table string, rows []Row) error {
	if len(rows) == 0 {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, s.timeout)
	defer cancel()
	var lines bytes.Buffer
	encoder := json.NewEncoder(&lines)
	encoder.SetEscapeHTML(false)
	for _, row := range rows {
		if err := encoder.Encode(row); err != nil {
			return err
		}
	}
	return insertFailure(table, s.client.InsertLines(ctx, table, lines.Bytes(), len(rows)))
}

// insertFailure is err as a log-safe error, a transientFailure when the same
// insert may succeed later. A refusal's text can quote the rows and a transport
// error names the endpoint, so neither is kept.
func insertFailure(table string, err error) error {
	var refused *tdbwriter.StatusError
	var transport *url.Error
	switch {
	case err == nil:
		return nil
	case tdbwriter.TableMissing(err):
		return fmt.Errorf("observedcatalog: TrajectDB has no table %s; apply its schema", table)
	case errors.As(err, &refused):
		failure := fmt.Errorf("observedcatalog: %s insert refused (HTTP %d, class %q)", table, refused.Status, refused.Class)
		if refused.Retryable() {
			return transientFailure{failure}
		}
		return failure
	case errors.As(err, &transport):
		return transportFailure(err, "observedcatalog: TrajectDB request failed")
	case errors.Is(err, tdbwriter.ErrInterrupted):
		return transientFailure{errors.New("observedcatalog: interrupted TrajectDB response")}
	}
	return fmt.Errorf("observedcatalog: %s insert not confirmed: %w", table, err)
}

// transportFailure classifies a failed request before replacing it with a
// log-safe error. Endpoint identity and scheme failures are configuration
// errors; refusal, reset, interruption and timeout are retried.
func transportFailure(err error, message string) error {
	var verification *tls.CertificateVerificationError
	var authority x509.UnknownAuthorityError
	var hostname x509.HostnameError
	var invalid x509.CertificateInvalidError
	var record tls.RecordHeaderError
	if errors.As(err, &verification) || errors.As(err, &authority) || errors.As(err, &hostname) ||
		errors.As(err, &invalid) || errors.As(err, &record) || errors.Is(err, http.ErrSchemeMismatch) {
		return errors.New(message + " (TLS verification or scheme mismatch)")
	}
	return transientFailure{errors.New(message)}
}
