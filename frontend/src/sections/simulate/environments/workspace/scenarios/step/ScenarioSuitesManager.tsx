import { useMemo } from "react";
import { useSnackbar } from "notistack";
import { useDeleteNamedSuite } from "src/api/simulate-environments/namedSuites";
import { runnableScenarioKey } from "src/api/simulate-environments/scenarioSelection";
import {
  useChangeScenarioTags,
  useEnvironmentTags,
} from "src/api/simulate-environments/scenarioTags";
import type { HarnessScenarioFieldApi } from "src/generated/api-contracts/api.schemas";
import { LIFECYCLE_STATE } from "../lifecycleView";
import resolveScenarioSelection from "../resolveScenarioSelection";
import TagsAndSuitesDrawer from "../TagsAndSuitesDrawer";
import type { ScenarioSuites } from "./useScenarioSuites";

const TAGS_FIELD = "tags";

interface ScenarioSuitesManagerProps {
  envId: string;
  open: boolean;
  onClose: () => void;
  suites: ScenarioSuites;
  // The unfiltered suite's filter catalogue, which counts each tag.
  suiteFields?: HarnessScenarioFieldApi[];
  // Whether archived scenarios are listed apart, so their tags are read too.
  hasStates: boolean;
  readOnly: boolean;
  onShowSuite: (suiteId: string) => void;
}

// The Suites drawer: create, rename, update and delete suites, and remove a tag everywhere. Mounted while closed, so a
// change still saving when it closes reports how it went.
export default function ScenarioSuitesManager({
  envId,
  open,
  onClose,
  suites: { namedSuites, createNamedSuite, updateNamedSuite },
  suiteFields,
  hasStates,
  readOnly,
  onShowSuite,
}: ScenarioSuitesManagerProps) {
  const { enqueueSnackbar } = useSnackbar();
  const deleteNamedSuite = useDeleteNamedSuite(envId);
  const environmentTagsQuery = useEnvironmentTags(envId, {
    enabled: Boolean(envId && open),
  });
  const changeScenarioTags = useChangeScenarioTags(envId);

  const suiteTagCounts = useMemo<Record<string, number>>(() => {
    const tagField = (suiteFields ?? []).find(
      (field) => field.value === TAGS_FIELD,
    );
    return tagField?.counts ?? {};
  }, [suiteFields]);

  const managedTags = useMemo(
    () =>
      (environmentTagsQuery.data ?? []).map((tagName: string) => ({
        id: tagName,
        name: tagName,
        count: suiteTagCounts[tagName] ?? 0,
      })),
    [environmentTagsQuery.data, suiteTagCounts],
  );

  const handleDeleteTagAcrossEnvironment = async (tagId: string) => {
    if (!envId) return;
    let taggedKeys: string[];
    try {
      const activeKeys = await resolveScenarioSelection(envId, {
        filters: { [TAGS_FIELD]: [tagId] },
        mode: "all",
        pick: runnableScenarioKey,
      });
      const archivedKeys = hasStates
        ? await resolveScenarioSelection(envId, {
            filters: {
              [TAGS_FIELD]: [tagId],
              lifecycle: LIFECYCLE_STATE.ARCHIVED,
            },
            mode: "all",
            pick: runnableScenarioKey,
          })
        : [];
      taggedKeys = [
        ...new Set([...activeKeys, ...archivedKeys].filter(Boolean)),
      ];
    } catch {
      enqueueSnackbar("Couldn't remove tag. Try again", { variant: "error" });
      return;
    }
    if (!taggedKeys.length) return;
    changeScenarioTags.mutate(
      {
        scenarioKeys: taggedKeys,
        add: [],
        remove: [tagId],
      },
      {
        onSuccess: () =>
          enqueueSnackbar(`Removed tag ${tagId}`, { variant: "success" }),
        onError: () =>
          enqueueSnackbar("Couldn't remove tag. Try again", {
            variant: "error",
          }),
      },
    );
  };

  return (
    <TagsAndSuitesDrawer
      open={open}
      onClose={onClose}
      suites={namedSuites}
      tags={managedTags}
      readOnly={readOnly}
      busy={
        createNamedSuite.isPending ||
        updateNamedSuite.isPending ||
        deleteNamedSuite.isPending ||
        changeScenarioTags.isPending
      }
      onCreateSuite={({ name, description }) =>
        createNamedSuite
          .mutateAsync({ name, description, scenario_keys: [] })
          .then(
            () => true,
            () => {
              enqueueSnackbar("Couldn't create suite. Try again", {
                variant: "error",
              });
              return false;
            },
          )
      }
      onRenameSuite={(suiteId, name) =>
        updateNamedSuite.mutate(
          { suiteId, name },
          {
            onError: () =>
              enqueueSnackbar("Couldn't rename suite. Try again", {
                variant: "error",
              }),
          },
        )
      }
      onDeleteSuite={(suiteId) =>
        deleteNamedSuite.mutate(
          { suiteId },
          {
            onError: () =>
              enqueueSnackbar("Couldn't delete suite. Try again", {
                variant: "error",
              }),
          },
        )
      }
      onPinLatestSuite={(suiteId, behindKeys) =>
        updateNamedSuite.mutate(
          {
            suiteId,
            pin_latest_keys: behindKeys,
          },
          {
            onError: () =>
              enqueueSnackbar("Couldn't update suite. Try again", {
                variant: "error",
              }),
          },
        )
      }
      onShowSuite={onShowSuite}
      onDeleteTag={(tagId) => void handleDeleteTagAcrossEnvironment(tagId)}
    />
  );
}
