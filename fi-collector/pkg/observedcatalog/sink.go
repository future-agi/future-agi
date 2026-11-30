package observedcatalog

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type ClickHouseConfig struct {
	URL, Database, Username, Password string
	Timeout                           time.Duration
	// Cluster is explicit: do not silently accept arbitrary Distributed targets.
	Cluster      string `yaml:"cluster"`
	InsertQuorum int    `yaml:"insert_quorum"`
}

const maxClickHouseRequestTimeout = 30 * time.Second

type ClickHouseSink struct {
	cfg    ClickHouseConfig
	origin *url.URL
	client *http.Client
}

func NewClickHouseSink(cfg ClickHouseConfig) (*ClickHouseSink, error) {
	u, err := url.Parse(cfg.URL)
	if err != nil || u == nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") || u.User != nil || u.RawQuery != "" || u.Fragment != "" || (u.Path != "" && u.Path != "/") {
		return nil, errors.New("observedcatalog: ClickHouse URL must be a bare HTTP origin")
	}
	if cfg.Database == "" || len(cfg.Database) > 128 {
		return nil, errors.New("observedcatalog: database required")
	}
	for i, c := range cfg.Database {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c == '_' || i > 0 && c >= '0' && c <= '9') {
			return nil, errors.New("observedcatalog: invalid database identifier")
		}
	}
	if cfg.Cluster != "" && (!regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`).MatchString(cfg.Cluster) || cfg.InsertQuorum < 1) {
		return nil, errors.New("observedcatalog: cluster requires a safe name and positive quorum")
	}
	if cfg.Cluster == "" && cfg.InsertQuorum != 0 {
		return nil, errors.New("observedcatalog: explicit quorum requires cluster")
	}
	if cfg.Timeout == 0 {
		cfg.Timeout = 10 * time.Second
	}
	if cfg.Timeout <= 0 || cfg.Timeout > maxClickHouseRequestTimeout {
		return nil, errors.New("observedcatalog: invalid ClickHouse timeout")
	}
	return &ClickHouseSink{cfg: cfg, origin: u, client: &http.Client{Timeout: cfg.Timeout, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}, nil
}

// Insert writes keys before values and acknowledges only complete synchronous
// writes. Multi-replica engines require an automatic majority quorum; single
// replicas and plain engines retain local-write semantics. This is not an
// all-replica read barrier. Partial results can replay the same observations.
func (s *ClickHouseSink) Insert(ctx context.Context, batch Batch) error {
	chunks, err := Chunk(batch)
	if err != nil {
		return err
	}
	for _, chunk := range chunks {
		if len(chunk.Keys) > 0 {
			if err := s.insert(ctx, KeyTable, chunk.Keys); err != nil {
				return err
			}
		}
		if len(chunk.Values) > 0 {
			if err := s.insert(ctx, ValueTable, chunk.Values); err != nil {
				return err
			}
		}
	}
	return nil
}

// Publish makes the sink the spool's publisher in direct mode: replay keeps a
// spool record until both index writes are confirmed, as the Kafka consumer
// commits an offset only after them.
func (s *ClickHouseSink) Publish(ctx context.Context, batch Batch) error {
	return s.Insert(ctx, batch)
}

// Known availability exceptions may arrive even with HTTP 200 after headers
// were flushed. Never propagate response bodies or request URLs into logs.
func clickHouseFailure(response *http.Response, err error) error {
	switch response.Header.Get("X-ClickHouse-Exception-Code") {
	case "159", "202", "209", "210", "242", "252", "285", "286", "319", "999":
		return transientFailure{err}
	case "":
		switch response.StatusCode {
		case http.StatusRequestTimeout, http.StatusTooManyRequests, http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout:
			return transientFailure{err}
		}
	}
	return err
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

func (s *ClickHouseSink) insert(ctx context.Context, table string, rows any) error {
	// Metadata and INSERT share the existing per-table deadline.
	ctx, cancel := context.WithTimeout(ctx, s.cfg.Timeout)
	defer cancel()
	quorum, err := s.insertQuorum(ctx, table)
	if err != nil {
		return err
	}
	var body bytes.Buffer
	encoder := json.NewEncoder(&body)
	encoder.SetEscapeHTML(false)
	switch values := rows.(type) {
	case []KeyRow:
		for _, r := range values {
			if err := encoder.Encode(r); err != nil {
				return err
			}
		}
	case []ValueRow:
		for _, r := range values {
			if err := encoder.Encode(r); err != nil {
				return err
			}
		}
	default:
		return errors.New("observedcatalog: unsupported rows")
	}
	u := *s.origin
	q := u.Query()
	q.Set("database", s.cfg.Database)
	q.Set("query", "INSERT INTO "+table+" FORMAT JSONEachRow")
	q.Set("async_insert", "0")
	q.Set("wait_end_of_query", "1")
	q.Set("insert_quorum", quorum)
	if s.cfg.Cluster != "" {
		q.Set("distributed_foreground_insert", "1")
	}
	// Leave response/transport headroom inside both the HTTP timeout and the
	// caller's remaining batch deadline. Quorum timeout is milliseconds.
	budget := s.cfg.Timeout
	if deadline, ok := ctx.Deadline(); ok && time.Until(deadline) < budget {
		budget = time.Until(deadline)
	}
	quorumMillis := (budget / 2).Milliseconds()
	if quorumMillis < 1 {
		return transientFailure{errors.New("observedcatalog: insufficient ClickHouse quorum deadline")}
	}
	q.Set("insert_quorum_timeout", strconv.FormatInt(quorumMillis, 10))
	u.RawQuery = q.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), &body)
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/x-ndjson")
	if s.cfg.Username != "" {
		req.SetBasicAuth(s.cfg.Username, s.cfg.Password)
	}
	response, err := s.client.Do(req)
	if err != nil {
		return transportFailure(err, "observedcatalog: ClickHouse request failed")
	}
	defer response.Body.Close()
	result, err := io.ReadAll(io.LimitReader(response.Body, 4097))
	if err != nil {
		return transientFailure{errors.New("observedcatalog: interrupted ClickHouse response")}
	}
	if len(result) > 4096 {
		return errors.New("observedcatalog: incomplete or oversized ClickHouse response")
	}
	// An INSERT has no result body. Do not acknowledge a late exception in a
	// response whose status was already sent as 200, or log server payloads.
	if response.StatusCode != http.StatusOK || len(strings.TrimSpace(string(result))) != 0 || response.Header.Get("X-ClickHouse-Exception-Code") != "" {
		return clickHouseFailure(response, fmt.Errorf("observedcatalog: %s insert not confirmed (HTTP %d)", table, response.StatusCode))
	}
	return nil
}

// ClickHouse 25.3's automatic quorum can time out waiting for another replica
// to confirm a one-replica table. Resolve the actual table before each write;
// never cache a single-replica downgrade across topology changes.
func (s *ClickHouseSink) insertQuorum(ctx context.Context, table string) (string, error) {
	var topology struct {
		Engine     string  `json:"engine"`
		EngineFull string  `json:"engine_full"`
		Replicas   *uint64 `json:"replicas"`
	}
	fields := "engine"
	if s.cfg.Cluster != "" {
		fields = "engine, engine_full"
	}
	engineQuery := `SELECT ` + fields + ` FROM system.tables
 WHERE database = {catalog:String} AND name = {table:String} LIMIT 2 FORMAT JSONEachRow`
	if err := s.catalogMetadata(ctx, table, engineQuery, &topology); err != nil {
		return "", err
	}
	if s.cfg.Cluster != "" {
		prefix := fmt.Sprintf("Distributed('%s','%s','%s_local',", s.cfg.Cluster, s.cfg.Database, table)
		if topology.Engine != "Distributed" || !strings.HasPrefix(strings.ReplaceAll(topology.EngineFull, " ", ""), prefix) {
			return "", errors.New("observedcatalog: catalog alias does not match configured cluster/local target")
		}
		if err := s.catalogMetadata(ctx, table+"_local", engineQuery, &topology); err != nil {
			return "", err
		}
		if topology.Engine != "ReplicatedAggregatingMergeTree" {
			return "", errors.New("observedcatalog: distributed catalog requires replicated local storage")
		}
		topology.Replicas = nil
		replicaQuery := `SELECT total_replicas AS replicas FROM system.replicas
 WHERE database = {catalog:String} AND table = {table:String} LIMIT 2 FORMAT JSONEachRow`
		if err := s.catalogMetadata(ctx, table+"_local", replicaQuery, &topology); err != nil {
			return "", err
		}
		if topology.Replicas == nil || *topology.Replicas < uint64(s.cfg.InsertQuorum) {
			return "", errors.New("observedcatalog: configured quorum exceeds verified replicas")
		}
		return strconv.Itoa(s.cfg.InsertQuorum), nil
	}
	if topology.Engine == "AggregatingMergeTree" {
		return "auto", nil
	}
	if topology.Engine == "ReplicatedAggregatingMergeTree" {
		topology.Replicas = nil
		replicaQuery := `SELECT total_replicas AS replicas FROM system.replicas
 WHERE database = {catalog:String} AND table = {table:String} LIMIT 2 FORMAT JSONEachRow`
		// Plain OSS tables must not require access to replication metadata.
		if err := s.catalogMetadata(ctx, table, replicaQuery, &topology); err != nil {
			return "", err
		}
		if topology.Replicas != nil && *topology.Replicas > 0 {
			if *topology.Replicas == 1 {
				return "1", nil
			}
			return "auto", nil
		}
	}
	return "", errors.New("observedcatalog: unsupported or missing ClickHouse catalog topology")
}

func (s *ClickHouseSink) catalogMetadata(ctx context.Context, table, query string, result any) error {
	u := *s.origin
	q := u.Query()
	q.Set("database", s.cfg.Database)
	q.Set("param_catalog", s.cfg.Database)
	q.Set("param_table", table)
	q.Set("query", query)
	q.Set("readonly", "1")
	q.Set("wait_end_of_query", "1")
	q.Set("max_threads", "1")
	q.Set("max_execution_time", "5")
	q.Set("max_memory_usage", "67108864")
	q.Set("max_result_rows", "2")
	q.Set("max_result_bytes", "4096")
	q.Set("result_overflow_mode", "throw")
	q.Set("output_format_json_quote_64bit_integers", "0")
	u.RawQuery = q.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), nil)
	if err != nil {
		return err
	}
	if s.cfg.Username != "" {
		req.SetBasicAuth(s.cfg.Username, s.cfg.Password)
	}
	response, err := s.client.Do(req)
	if err != nil {
		return transportFailure(err, "observedcatalog: ClickHouse topology request failed")
	}
	defer response.Body.Close()
	body, err := io.ReadAll(io.LimitReader(response.Body, 4097))
	if err != nil {
		return transientFailure{errors.New("observedcatalog: interrupted ClickHouse topology response")}
	}
	if len(body) > 4096 || response.StatusCode != http.StatusOK || response.Header.Get("X-ClickHouse-Exception-Code") != "" {
		return clickHouseFailure(response, errors.New("observedcatalog: ClickHouse topology not confirmed (check system.tables/system.replicas SELECT grants)"))
	}
	if err := json.Unmarshal(body, result); err != nil {
		return errors.New("observedcatalog: invalid ClickHouse topology response")
	}
	return nil
}
