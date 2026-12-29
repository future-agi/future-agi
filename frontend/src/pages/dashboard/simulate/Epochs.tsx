import { Helmet } from "react-helmet-async";
import EpochsPage from "src/sections/simulate/epochs/EpochsPage";

export default function EpochsRoute() {
  return (
    <>
      <Helmet>
        <title>Epochs | Future AGI</title>
      </Helmet>
      <EpochsPage />
    </>
  );
}
