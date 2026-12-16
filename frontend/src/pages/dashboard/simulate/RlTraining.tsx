import { Helmet } from "react-helmet-async";
import RlTrainingPage from "src/sections/simulate/rl-training/RlTrainingPage";

export default function RlTrainingRoute() {
  return (
    <>
      <Helmet>
        <title>RL training | Future AGI</title>
      </Helmet>
      <RlTrainingPage />
    </>
  );
}
