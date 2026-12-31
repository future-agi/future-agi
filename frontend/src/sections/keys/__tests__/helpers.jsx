import PropTypes from "prop-types";
import axios from "src/utils/axios";
import { fireEvent, render, screen } from "src/utils/test-utils";
import DevKeysView from "../view/dev-keys-view";
import { createKeysApi } from "./keysApi";

/** The page on an in-memory key API; returns the requests it made. */
export async function renderPage({ state, today = false } = {}) {
  const stub = createKeysApi({ state, today });
  const requests = [];
  axios.defaults.adapter = (config) => {
    requests.push(config);
    return stub(config);
  };
  render(<DevKeysView />);
  if (!state)
    await screen.findByText("Checkout production", {}, { timeout: 10000 });
  return requests;
}

export const creates = (requests) =>
  requests
    .filter(({ url }) => url.includes("generate_secret_key"))
    .map(({ data }) => JSON.parse(data));

export const button = (name) => screen.getByRole("button", { name });

export async function openPicker() {
  fireEvent.click(button("Create API key"));
  await screen.findByText("Where does your code run?", {}, { timeout: 10000 });
}

export async function openForm(choice) {
  await openPicker();
  fireEvent.click(button(choice));
  return screen.getByRole("textbox", { name: /Key name/ });
}

export async function createKey(choice, name = "New key") {
  fireEvent.change(await openForm(choice), { target: { value: name } });
  fireEvent.click(button("Create key"));
  await screen.findByRole("heading", { name: "API key created" });
}

/** Stand-in for the MUI picker: what matters is the date, not the calendar. */
export function FakeDatePicker({ label, onChange, slotProps }) {
  return (
    <>
      <input
        aria-label={label}
        onChange={(e) =>
          onChange(
            e.target.value ? new Date(`${e.target.value}T12:00:00`) : null,
          )
        }
      />
      <span>{slotProps.textField.helperText}</span>
    </>
  );
}
FakeDatePicker.propTypes = {
  label: PropTypes.string,
  onChange: PropTypes.func,
  slotProps: PropTypes.object,
};
