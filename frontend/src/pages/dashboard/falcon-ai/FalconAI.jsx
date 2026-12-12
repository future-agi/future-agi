import { Helmet } from "react-helmet-async";
import CapabilityGate from "src/components/capability-gate";
import FalconAIFullPage from "src/sections/falcon-ai/FalconAIFullPage";

export default function FalconAIPage() {
  return (
    <>
      <Helmet>
        <title>Chat</title>
      </Helmet>
      <CapabilityGate feature="falcon_ai">
        <FalconAIFullPage />
      </CapabilityGate>
    </>
  );
}
