import { GitHubCodeForm, UploadCodeForm } from "./ConnectCodeForm";
import ChatEndpointForm from "./ChatEndpointForm";
import CuaEndpointForm from "./CuaEndpointForm";
import HostedPlatformForm from "./HostedPlatformForm";
import UrlToGymForm from "./UrlToGymForm";
import { UI_ONLY_FORMS } from "./uiOnly";
import ScratchForm from "../starts/ScratchForm";
import FromCodeForm from "../starts/FromCodeForm";
import ContainerImageForm from "../starts/ContainerImageForm";
import McpForm from "../starts/McpForm";
import SandboxForm from "../starts/SandboxForm";
import ReadyEnvironmentPanel from "../starts/ReadyEnvironmentPanel";

// Each way in's setup form, by its `setup.panel`.
export const FORMS_BY_PANEL = {
  repo: GitHubCodeForm,
  upload: UploadCodeForm,
  hosted: HostedPlatformForm,
  livekit: HostedPlatformForm,
  phone: HostedPlatformForm,
  chat_endpoint: ChatEndpointForm,
  cuaEndpoint: CuaEndpointForm,
  urlToGym: UrlToGymForm,
  scratch: ScratchForm,
  fromCode: FromCodeForm,
  containerImage: ContainerImageForm,
  mcpWorld: McpForm,
  sandbox: SandboxForm,
  ready: ReadyEnvironmentPanel,
  ...UI_ONLY_FORMS,
};
