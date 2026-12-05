import { Helmet } from "react-helmet-async";
import RlTrainingView from "src/sections/simulate/rl-training/RlTrainingView";

export default function RlTrainingPage() {
  return (
    <>
      <Helmet>
        <title>RL training | Future AGI</title>
      </Helmet>
      <RlTrainingView />
    </>
  );
}
