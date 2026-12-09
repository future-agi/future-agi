// Return addresses a browser would follow to another host, or not as a path.
export const FOREIGN_RETURN_ADDRESSES = [
  ["a backslash after the slash", "/\\evil.example"],
  ["a backslash path", "/\\evil.example/dashboard"],
  ["a tab between the slashes", "/\t/evil.example"],
  ["a newline between the slashes", "/\n/evil.example"],
  ["a protocol-relative address", "//evil.example"],
  ["an absolute foreign address", "https://evil.example/dashboard"],
  // A script address is a case the guard must refuse, so the test needs one.
  // eslint-disable-next-line no-script-url
  ["a javascript: address", "javascript:alert(document.domain)"],
];

export const SAME_SITE_RETURN_ADDRESSES = [
  "/dashboard/observe",
  "/shared/fake-return?tab=traces#row-3",
];
