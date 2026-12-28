package pricing

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
)

// patternSchema holds the columns customPricingQuery reads.
const patternSchema = `
CREATE TABLE accounts_workspace (
  id uuid PRIMARY KEY, organization_id uuid NOT NULL, is_default boolean NOT NULL);
CREATE TABLE model_hub_customaimodel (
  id uuid PRIMARY KEY, organization_id uuid NOT NULL, workspace_id uuid,
  user_model_id varchar(255) NOT NULL, match_pattern varchar(200) NOT NULL DEFAULT '',
  match_priority integer NOT NULL DEFAULT 0, created_at timestamptz NOT NULL,
  deleted boolean NOT NULL DEFAULT false,
  input_token_cost double precision, output_token_cost double precision);
CREATE TABLE model_hub_customaimodelprice (
  custom_model_id uuid NOT NULL, effective_from timestamptz NOT NULL,
  input_token_cost double precision, output_token_cost double precision);
`

type patternCase struct {
	Name string
	Rows []struct {
		UserModelID   string  `json:"user_model_id"`
		MatchPattern  string  `json:"match_pattern"`
		MatchPriority int     `json:"match_priority"`
		Input         float64 `json:"input"`
	}
	Model    string
	Expected *float64
}

// TestPostgresCustomPricingPatternCases runs the case table that Django's
// pricing test also runs, so the two match rules stay the same.
func TestPostgresCustomPricingPatternCases(t *testing.T) {
	dsn := os.Getenv("OBS_TEST_PG_DSN")
	if dsn == "" {
		t.Skip("set OBS_TEST_PG_DSN for isolated PostgreSQL integration")
	}
	u, err := url.Parse(dsn)
	if err != nil || u.Hostname() != "127.0.0.1" || u.Port() == "" || u.Scheme != "postgres" {
		t.Fatal("test PostgreSQL must be loopback with explicit port")
	}
	raw, err := os.ReadFile("../../../futureagi/tracer/tests/fixtures/custom_pattern_cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []patternCase
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	admin, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	database := fmt.Sprintf("pricing_test_%d", time.Now().UnixNano())
	if _, err := admin.Exec(ctx, "CREATE DATABASE "+database); err != nil {
		admin.Close(ctx)
		t.Fatal(err)
	}
	u.Path = "/" + database
	conn, err := pgx.Connect(ctx, u.String())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		conn.Close(ctx)
		if _, err := admin.Exec(ctx, "DROP DATABASE "+database+" WITH (FORCE)"); err != nil {
			t.Error(err)
		}
		admin.Close(ctx)
	})
	if _, err := conn.Exec(ctx, patternSchema); err != nil {
		t.Fatal(err)
	}

	start := time.Now().Add(-24 * time.Hour)
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			org, ws := uuid.NewString(), uuid.NewString()
			if _, err := conn.Exec(ctx, `INSERT INTO accounts_workspace VALUES ($1, $2, true)`, ws, org); err != nil {
				t.Fatal(err)
			}
			for i, row := range tc.Rows {
				if _, err := conn.Exec(ctx,
					`INSERT INTO model_hub_customaimodel
					 (id, organization_id, workspace_id, user_model_id, match_pattern,
					  match_priority, created_at, input_token_cost, output_token_cost)
					 VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 0)`,
					uuid.NewString(), org, ws, row.UserModelID, row.MatchPattern,
					row.MatchPriority, start.Add(time.Duration(i)*time.Minute), row.Input); err != nil {
					t.Fatal(err)
				}
			}
			var in, out float64
			var froms []time.Time
			var ins, outs []float64
			err := conn.QueryRow(ctx, customPricingQuery, org, tc.Model, ws).Scan(&in, &out, &froms, &ins, &outs)
			switch {
			case tc.Expected == nil:
				if !errors.Is(err, pgx.ErrNoRows) {
					t.Fatalf("want no row, got %v (err %v)", in, err)
				}
			case err != nil:
				t.Fatal(err)
			case in != *tc.Expected:
				t.Fatalf("want %v, got %v", *tc.Expected, in)
			}
		})
	}
}
