// The longest a double click takes.
const DOUBLE_CLICK_MS = 600;
/** Whether this is the second click of the double click on Annotate that asked
 * for the form. It is meant for nothing that stands there by then. `openedAt`:
 * a ref, see AnnotationForm. */
export const isSecondClick = (event, openedAt) =>
  event?.detail > 1 && Date.now() - openedAt.current < DOUBLE_CLICK_MS;
