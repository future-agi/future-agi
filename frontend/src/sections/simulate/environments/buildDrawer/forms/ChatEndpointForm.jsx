import PropTypes from "prop-types";
import PlatformConnectFlow from "src/sections/agent-playground/connect/PlatformConnectFlow";

export default function ChatEndpointForm({ onBusyChange }) {
  return (
    <PlatformConnectFlow
      platform="chat_endpoint"
      modality="text"
      onBusyChange={onBusyChange}
    />
  );
}

ChatEndpointForm.propTypes = {
  onBusyChange: PropTypes.func,
};
