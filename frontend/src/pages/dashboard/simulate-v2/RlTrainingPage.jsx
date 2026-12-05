import { Helmet } from "react-helmet-async";
import { SimStoreProvider } from "src/sections/simulate-v2/store";
import RlTrainingList from "src/sections/simulate-v2/workspace/rl/RlTrainingList";

/** Simulate → RL training: every chat environment your trainer can train on. */
export default function RlTrainingPage() {
  return (
    <SimStoreProvider>
      <Helmet>
        <title>RL training · Future AGI</title>
      </Helmet>
      <RlTrainingList />
    </SimStoreProvider>
  );
}
