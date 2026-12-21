/**
 * Build the API-accepted column payload for synthetic dataset generation.
 *
 * Edit flows populate form state from server column objects that may carry
 * response-only metadata (such as `status`, `id`, or timestamps). Sending
 * unknown fields causes API validation errors, so only accepted fields are
 * included.
 */
export function buildSyntheticColumnPayload(
  item,
  { description, property, markAsNew = false } = {},
) {
  return {
    name: item.name,
    data_type: item.data_type ?? item.dataType,
    description: description ?? item.description,
    property: property ?? {},
    ...(markAsNew && { is_new: true, skip: true }),
  };
}
