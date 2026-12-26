import { Helmet } from "react-helmet-async";
import EnvironmentsHome from "src/sections/simulate/environments/EnvironmentsHome";

export default function EnvironmentsHomePage() {
  return (
    <>
      <Helmet>
        <title>RL Environments | Future AGI</title>
      </Helmet>
      <EnvironmentsHome />
    </>
  );
}
