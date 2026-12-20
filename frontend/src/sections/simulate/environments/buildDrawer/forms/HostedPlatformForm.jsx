import PropTypes from "prop-types";
import { useSearchParams } from "react-router-dom";
import PanelHostedPlatform from "../../panels/PanelHostedPlatform";
import { PLATFORM_BY_TYPE } from "../../hostedPlatforms";
import { BUILD_AGENT_TYPE_PARAM, buildDraftKey } from "../buildDraft";

export default function HostedPlatformForm({ item, onBusyChange }) {
  const [params] = useSearchParams();
  return (
    <PanelHostedPlatform
      key={item?.id}
      platformByType={PLATFORM_BY_TYPE[item?.id]}
      initialAgentType={params.get(BUILD_AGENT_TYPE_PARAM)}
      onBusyChange={onBusyChange}
      draftKey={item?.id ? buildDraftKey(item.id, "form") : undefined}
    />
  );
}

HostedPlatformForm.propTypes = {
  item: PropTypes.object,
  onBusyChange: PropTypes.func,
};
