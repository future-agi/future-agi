import React, { useMemo, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { Button, Stack, Typography } from "@mui/material";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { notify } from "src/sections/common/ux/toast";
import {
  collabError,
  useTranslate,
  useTranslateInfo,
} from "src/api/develop/row-collab";
import useRowViewUrl from "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl";
import { useDataGridView } from "src/sections/develop-detail/DataTab/DataGrid/useDataGridView";
import TranslateMenu from "./TranslateMenu";
import TranslationBlock from "./TranslationBlock";
import { notOfferedLine } from "./notOffered";
import {
  OTHER_LANGUAGE_VIEW,
  sectionFields,
  sectionTargets,
} from "./translateModel";

function translationBatches(ids, fields, limits) {
  const maxFields = limits?.max_fields ?? 16;
  const maxCharacters = limits?.max_characters ?? 12000;
  const batches = [];
  let batch = [];
  let characters = 0;
  for (const id of ids) {
    // Older prototype metadata has no lengths: use safe singleton requests.
    const length =
      fields.find((field) => field.column_id === id)?.character_count ??
      maxCharacters;
    if (length > maxCharacters) {
      throw new Error("A selected field exceeds the translation text limit.");
    }
    if (batch.length >= maxFields || characters + length > maxCharacters) {
      if (batch.length) batches.push(batch);
      batch = [];
      characters = 0;
    }
    batch.push(id);
    characters += length;
  }
  if (batch.length) batches.push(batch);
  return batches;
}

/**
 * W4-8: "Translate section" for one Row view section. `names` = the
 * section's field names. Returns `{menu, block}` (null when the section's
 * fields offer no target after a successful read). While the read is out the
 * header shows nothing, so a row opened from the grid carries no loading
 * line per section; a failed read says so with a retry (rather than looking
 * like no targets), and an offline read says it is waiting for a connection.
 */
export default function useSectionTranslate(names) {
  const { dataset: datasetId } = useParams();
  const { rowId } = useRowViewUrl();
  const enabled = Boolean(datasetId && rowId && names?.length);
  const info = useTranslateInfo(
    enabled ? datasetId : undefined,
    enabled ? rowId : undefined,
  );
  const translate = useTranslate(datasetId);
  const gridView = useDataGridView(datasetId);
  const [result, setResult] = useState(null);
  // Statistics must never block the selected row's available targets.
  const summary = useTranslateInfo(datasetId, null, {
    enabled: Boolean(result),
  });
  const key = (names ?? []).join("|");
  // `key` stands for `names` (a new array each render, the same fields).
  const fields = useMemo(
    () => sectionFields(info.data?.fields, key ? key.split("|") : []),
    [info.data, key],
  );
  const targets = useMemo(
    () => sectionTargets(fields, info.data?.languages),
    [fields, info.data],
  );
  const [forRow, setForRow] = useState(null);
  const [translating, setTranslating] = useState(false);
  const inFlight = useRef(false);
  const metadataUnavailable = info.isLoading || info.isPaused || info.isError;
  const metadataNotice = info.isError || info.isPaused;
  if (
    !enabled ||
    notOfferedLine("dataset.collab.translate") ||
    (!targets.length && !metadataUnavailable)
  )
    return { menu: null, block: null };
  const pick = async (t) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setTranslating(true);
    setResult(null);
    setForRow(rowId);
    let combined = null;
    try {
      for (const batch of translationBatches(
        t.fields,
        fields,
        info.data?.limits,
      )) {
        const res = await translate.mutateAsync({
          row_id: rowId,
          column_ids: batch,
          target: t.code,
        });
        combined = combined
          ? {
              ...res,
              translations: [...combined.translations, ...res.translations],
              cost_usd:
                combined.cost_usd == null || res.cost_usd == null
                  ? null
                  : combined.cost_usd + res.cost_usd,
            }
          : res;
        setResult(combined);
      }
    } catch (e) {
      const message = collabError(e, "Couldn't translate this section.");
      notify(
        combined
          ? `Translated ${combined.translations.length} of ${t.fields.length} fields. ${message}`
          : message,
        { variant: "error" },
      );
    } finally {
      inFlight.current = false;
      setTranslating(false);
    }
  };
  // Keep the request bounded even when the summary contains thousands of IDs.
  // Both readers evaluate this live predicate inside the authorized dataset.
  const showOthers = async () => {
    try {
      const fresh = await summary.refetch({ throwOnError: true });
      const ids = fresh.data?.other_language_rows?.row_ids ?? [];
      if (!ids.length) {
        notify("No rows are in another language now.", { variant: "info" });
        return;
      }
      gridView.setCollabView({
        key: "system:language",
        value: "__other__",
        label: OTHER_LANGUAGE_VIEW,
      });
    } catch (e) {
      notify(collabError(e, "Couldn't read those rows."), { variant: "error" });
    }
  };
  return {
    menu: metadataUnavailable ? (
      metadataNotice ? (
        <Stack
          gap={0.5}
          alignItems="flex-start"
          data-testid="section-translation-info"
        >
          {info.isError && (
            <Typography role="alert" typography="s3" color="error.main">
              Couldn&apos;t load translation options.
            </Typography>
          )}
          {info.isPaused && (
            <Typography role="status" typography="s3" color="text.secondary">
              Translation options are waiting for a connection.
            </Typography>
          )}
          {info.isError && (
            <Button
              size="small"
              disabled={info.isFetching || info.isPaused}
              onClick={() => info.refetch()}
            >
              Retry translation options
            </Button>
          )}
        </Stack>
      ) : null
    ) : (
      <TranslateMenu
        targets={targets}
        onPick={pick}
        busy={translating || translate.isPending}
      />
    ),
    block:
      result && forRow === rowId ? (
        <TranslationBlock
          result={result}
          info={summary.data ?? info.data}
          // The view is a `system:language` filter of the grid.
          onShowOtherRows={
            isSurfaceShown("dataset.filtersSystem.pills")
              ? showOthers
              : undefined
          }
          onClose={() => setResult(null)}
        />
      ) : null,
  };
}
