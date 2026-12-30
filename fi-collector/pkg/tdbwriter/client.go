package tdbwriter

import "context"

// Client talks to TrajectDB as a Writer does, for callers that keep the rows
// themselves until they are confirmed (the observed catalog's spool, a replay's
// own file). It has no dead-letter file and touches no local path. It sends
// rows and the API key to the configured URL only: a redirect is an error.
type Client struct{ w *Writer }

// NewClient validates cfg, whose DeadLetterFile is not used.
func NewClient(cfg Config) (*Client, error) {
	w, err := connect(cfg)
	if err != nil {
		return nil, err
	}
	w.client.CheckRedirect = followRedirects(0)
	return &Client{w: w}, nil
}

// InsertLines sends lines, rows JSON rows of one line each, to table in one
// insert and tries once. It returns nil only when TrajectDB confirmed every
// row; a refused insert stored none of them. The rows are never in the error,
// but a *StatusError's Message can quote them.
func (c *Client) InsertLines(ctx context.Context, table string, lines []byte, rows int) error {
	target := c.w.insertURL(table)
	_, err := c.w.doRequest(ctx, target, idempotencyKey(target, lines), lines, rows)
	return err
}

// InsertTable is Writer.InsertTable.
func (c *Client) InsertTable(ctx context.Context, table string, rows []map[string]any) ([]bool, error) {
	return c.w.InsertTable(ctx, table, rows)
}

// Query is Writer.Query.
func (c *Client) Query(ctx context.Context, sql string, params map[string]string, limit int) ([]byte, error) {
	return c.w.Query(ctx, sql, params, limit)
}

// DeletedTraces is Writer.DeletedTraces.
func (c *Client) DeletedTraces(ctx context.Context, projectID string, traceIDs []string) (map[string]bool, error) {
	return c.w.DeletedTraces(ctx, projectID, traceIDs)
}
