// GET /model-hub/custom-models/ as the server answers it: CustomAIModelView with
// ExtendedPageNumberPagination, 10 rows a page unless `limit` asks for more.
// test_custom_models_api.py (test_list_custom_models_page_shape) pins the shape.

export const customModelRow = (row) => ({
  created_at: "2026-12-01T10:00:00Z",
  deleted: false,
  provider: "openai",
  input_token_cost: 1,
  output_token_cost: 2,
  config_json: { key: "te********ey" },
  user: "Maya Chen",
  updated_at: "2026-12-01T10:00:00Z",
  read_only: false,
  volume: 0,
  total_count: 0,
  ...row,
});

const URL = "http://localhost/model-hub/custom-models/";

export const customModelPage = (rows, { page = 1, limit = 10 } = {}) => {
  const pages = Math.max(1, Math.ceil(rows.length / limit));
  const link = (to) => `${URL}?limit=${limit}&page=${to}`;
  return {
    count: rows.length,
    next: page < pages ? link(page + 1) : null,
    previous: page > 1 ? link(page - 1) : null,
    results: rows.slice((page - 1) * limit, page * limit),
    total_pages: pages,
    current_page: page,
  };
};
