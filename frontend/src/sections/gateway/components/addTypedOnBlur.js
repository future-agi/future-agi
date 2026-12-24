export const addTypedOnBlur = (add) => (event) => {
  const typed = String(event.target.value ?? "").trim();
  if (typed) add(typed);
};
