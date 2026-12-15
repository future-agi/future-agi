import { flattenArray } from "src/utils/flatten-array";

// ----------------------------------------------------------------------

// Search-only names for a page: matched, never shown. "Simulate" and
// "Simulation" are the retired product name, kept so old habits still find
// the RL environments pages.
const SEARCH_ALIASES_BY_PATH = Object.freeze({
  "/dashboard/simulate/environments": [
    "RL Environments",
    "RL",
    "Reinforcement Learning",
    "Environment",
    "Environments",
    "Simulation",
    "Simulate",
  ],
  "/dashboard/simulate/improvements": [
    "RL Environments",
    "RL",
    "Reinforcement Learning",
    "Epochs",
    "Improvements",
    "Simulation",
    "Simulate",
  ],
});

function collectKeywords(option) {
  const fromOption = Array.isArray(option.keywords) ? option.keywords : [];
  const fromPath = SEARCH_ALIASES_BY_PATH[option.path] ?? [];
  return [...fromOption, ...fromPath];
}

export function getAllItems({ data }) {
  const reduceItems = data
    .map((list) => handleLoop(list.items, list.subheader))
    .flat();

  const items = flattenArray(reduceItems).map((option) => {
    const group = splitPath(reduceItems, option.path);
    const keywords = collectKeywords(option);

    return {
      group: group && group.length > 1 ? group[0] : option.subheader,
      title: option.title,
      path: option.path,
      ...(keywords.length ? { keywords } : {}),
    };
  });

  return items;
}

// ----------------------------------------------------------------------

export function applyFilter({ inputData, query }) {
  const normalized = typeof query === "string" ? query.trim().toLowerCase() : "";
  if (!normalized) {
    return inputData;
  }

  const tokens = normalized.split(/\s+/).filter(Boolean);
  return inputData.filter((item) => {
    const haystack = [
      item.title,
      item.group,
      item.path,
      ...(Array.isArray(item.keywords) ? item.keywords : []),
    ]
      .filter((value) => typeof value === "string" && value.length > 0)
      .join(" ")
      .toLowerCase();

    return tokens.every((token) => haystack.includes(token));
  });
}

// ----------------------------------------------------------------------

export function splitPath(array, key) {
  let stack = array.map((item) => ({
    path: [item.title],
    currItem: item,
  }));

  while (stack.length) {
    const { path, currItem } = stack.pop();

    if (currItem.path === key) {
      return path;
    }

    if (currItem.children?.length) {
      stack = stack.concat(
        currItem.children.map((item) => ({
          path: path.concat(item.title),
          currItem: item,
        })),
      );
    }
  }
  return null;
}

// ----------------------------------------------------------------------

export function handleLoop(array, subheader) {
  return array?.map((list) => ({
    subheader,
    ...list,
    ...(list.children && {
      children: handleLoop(list.children, subheader),
    }),
  }));
}

// ----------------------------------------------------------------------

export function groupedData(array) {
  const group = array.reduce((groups, item) => {
    groups[item.group] = groups[item.group] || [];

    groups[item.group].push(item);

    return groups;
  }, {});

  return group;
}
