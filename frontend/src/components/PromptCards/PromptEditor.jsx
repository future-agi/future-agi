import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
} from "react";
import Quill from "src/utils/quillHtmlExport";
import "./PromptCardEditor.css";
import PropTypes from "prop-types";
import { Box, useTheme } from "@mui/material";
import {
  getBlocks,
  handleRemoveEditVariable,
  normalizeContentBlocks,
  placeEditBolt,
  handleRemoveAllImages,
} from "./common";
import { PromptContentTypes } from "src/utils/constants";
import EditVariableBolt from "./Blots/EditVariableBlot";
import ImageBlot from "./Blots/ImageBlot";
import AudioBlot from "./Blots/AudioBlot";
import { getRandomId } from "src/utils/utils";
import "quill-mention/dist/quill.mention.css";
import "quill-mention"; // Ensure it's available globally
import "quill-mention/autoregister";
import PdfBlot from "./Blots/PdfBlot";
import { useSnackbar } from "src/components/snackbar";
import { setEmbedCallbacks } from "./Blots/embedCallbacks";
import { MEDIA_EMBED_CLASS } from "./Blots/MediaBlockEmbed";
import { createPromptClipboardHandlers } from "./clipboard/promptClipboardHandlers";
import { useClipboardProvenance } from "./clipboard/useClipboardProvenance";
import {
  attachCardSelection,
  createKeyboardBindings,
  removeMediaEmbedById,
  syncSelectedEmbeds,
} from "./editorBindings";
import {
  ALL_MEDIA_KINDS,
  NO_MEDIA_KINDS,
  OMISSION_MESSAGES,
} from "./clipboard/constants";

Quill.register("formats/EditVariable", EditVariableBolt);
Quill.register("formats/ImageBlot", ImageBlot);
Quill.register("formats/AudioBlot", AudioBlot);
Quill.register("formats/PdfBlot", PdfBlot);

const expandableCSS = {
  minHeight: "30px",
  maxHeight: "400px",
  overflowY: "auto",
};

const PromptEditor = React.forwardRef(
  (
    {
      placeholder,
      appliedVariableData,
      prompt,
      onPromptChange,
      openVariableEditor,
      onSelectionChange,
      setSelectedImage,
      dropdownOptions = [],
      showEditEmbed = true,
      mentionEnabled = false,
      mentionDenotationChars,
      onMentionSelect,
      allowVariables = true,
      inputRef,
      disabled,
      expandable,
      label,
      sx,
      allVariablesValid = false,
      variableValidator,
      jinjaMode = false,
      // Fail closed: a mount that never opts in cannot receive attachment
      // references by paste. PromptCard/ExpandedPrompt pass the kinds their
      // attach menu allows.
      allowedMediaTypes = NO_MEDIA_KINDS,
    },
    quillRef,
  ) => {
    const previousAppliedVariableData = useRef(appliedVariableData);

    const containerRef = useRef(null);

    const handleRemoveImage = useCallback(
      (id) => removeMediaEmbedById(quillRef.current, "ImageBlot", id),
      [quillRef],
    );
    const handleRemoveAudio = useCallback(
      (id) => removeMediaEmbedById(quillRef.current, "AudioBlot", id),
      [quillRef],
    );
    const handleRemovePdf = useCallback(
      (id) => removeMediaEmbedById(quillRef.current, "PdfBlot", id),
      [quillRef],
    );

    const defaultValue = useMemo(() => {
      const blocks = normalizeContentBlocks(prompt) || [];
      const delta = { ops: [] };

      blocks.forEach((block) => {
        if (block.type === PromptContentTypes.IMAGE_URL) {
          // Add image embed
          delta.ops.push({
            insert: {
              ImageBlot: {
                url: block?.image_url?.url,
                name: block?.image_url?.img_name,
                size: block?.image_url?.img_size,
                setSelectedImage,
                id: getRandomId(),
                handleRemoveImage,
              },
            },
          });
          // Add newline after image unless it's the last block
          // if (index < blocks.length - 1) {
          //   delta.ops.push({ insert: "\n" });
          // }
        } else if (block.type === PromptContentTypes.AUDIO_URL) {
          delta.ops.push({
            insert: {
              AudioBlot: {
                url: block?.audio_url?.url,
                name: block?.audio_url?.audio_name,
                size: block?.audio_url?.audio_size,
                mimeType: block?.audio_url?.audio_type,
                id: getRandomId(),
                handleRemoveAudio,
              },
            },
          });
        } else if (block.type === PromptContentTypes.PDF_URL) {
          delta.ops.push({
            insert: {
              PdfBlot: {
                url: block?.pdf_url?.url,
                name: block?.pdf_url?.file_name,
                size: block?.pdf_url?.pdf_size,
                id: getRandomId(),
                handleRemovePdf,
              },
            },
          });
        } else if (block.type === PromptContentTypes.TEXT) {
          // Add text content
          delta.ops.push({ insert: block.text });
          // Add newline after text unless it's the last block
          // if (index < blocks.length - 1) {
          //   delta.ops.push({ insert: "\n" });
          // }
        }
      });

      const lastBlock = blocks?.[blocks?.length - 1] ?? blocks?.[0];
      if (
        lastBlock?.type !== PromptContentTypes.TEXT ||
        lastBlock?.text === ""
      ) {
        delta.ops.push({ insert: "\n" });
      }

      return delta;
    }, [
      handleRemoveAudio,
      handleRemoveImage,
      handleRemovePdf,
      prompt,
      setSelectedImage,
    ]);

    const defaultValueRef = useRef(defaultValue);

    // Sync Quill content when prompt prop changes after initial mount
    // (e.g. async API load, or an AI replacement that rewrites the whole text).
    // The prevPromptTextRef dedup prevents the normal typing loop: when the
    // user types, our own onPromptChange bubbles up and comes back as a new
    // prompt prop — but the derived newText matches prevPromptTextRef so we
    // short-circuit before touching Quill.
    const hasInitializedRef = useRef(false);
    const prevPromptTextRef = useRef("");
    useEffect(() => {
      if (!hasInitializedRef.current) {
        hasInitializedRef.current = true;
        return;
      }
      // Another role changes the placeholder, and the editor is built again:
      // from the text of now, not the one it opened with.
      defaultValueRef.current = defaultValue;
      // Normalize trailing newlines on BOTH sides of the comparison — Quill
      // always keeps a trailing "\n" in its document, and getBlocks() carries
      // that newline into the block text, so a raw compare would always miss.
      const rawNewText = prompt?.map((b) => b.text || "").join("") || "";
      const newText = rawNewText.replace(/\n+$/, "");
      if (newText === prevPromptTextRef.current) return;
      prevPromptTextRef.current = newText;

      const quill = quillRef.current;
      if (!quill) return;
      // Use getBlocks() instead of getText() to normalize EditVariable embeds
      // back to "}" — getText() returns \uFFFC for embeds, causing a false
      // mismatch that triggers setContents and resets the cursor to position 0.
      const currentBlocks = getBlocks(quill);
      const currentText = currentBlocks
        .map((b) => b.text || "")
        .join("")
        .replace(/\n+$/, "");
      if (currentText === newText) return;
      // Sync incoming prop silently so Quill does not echo a trailing newline back as an edit.
      const wasEmpty = quill.getLength() <= 1;
      quill.setContents(defaultValue, "silent");

      // setContents drops all formatting, so re-apply variable coloring /
      // validator styling to any {{variable}} tokens in the new content.
      if (allowVariables) {
        placeEditBolt(
          quill,
          appliedVariableData,
          theme,
          openVariableEditor,
          showEditEmbed,
          allVariablesValid,
          variableValidator,
          jinjaMode,
        );
      }
      // A stored text that arrives after the editor opened is not an undo step.
      // Over an existing text it stays one, so undo brings that text back.
      if (wasEmpty) quill.history.clear();
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [prompt]); // depend on prompt (string content), not defaultValue (new object each render)

    const theme = useTheme();

    useEffect(() => {
      if (
        JSON.stringify(previousAppliedVariableData.current) !==
        JSON.stringify(appliedVariableData)
      ) {
        const quill = quillRef.current;

        if (allowVariables) {
          placeEditBolt(
            quill,
            appliedVariableData,
            theme,
            openVariableEditor,
            showEditEmbed,
            allVariablesValid,
            variableValidator,
            jinjaMode,
          );
        }
        previousAppliedVariableData.current = appliedVariableData;
      }
    }, [appliedVariableData]);

    useEffect(() => {
      const quill = quillRef.current;
      if (allowVariables) {
        placeEditBolt(
          quill,
          appliedVariableData,
          theme,
          openVariableEditor,
          showEditEmbed,
          allVariablesValid,
          variableValidator,
          jinjaMode,
        );
      } else {
        handleRemoveEditVariable(quill);
        handleRemoveAllImages(quill);
      }
    }, [allowVariables]);

    // Re-validate when variableValidator changes (e.g., global variables API returns)
    useEffect(() => {
      if (!variableValidator) return;
      const quill = quillRef.current;
      if (quill && allowVariables) {
        placeEditBolt(
          quill,
          appliedVariableData,
          theme,
          openVariableEditor,
          showEditEmbed,
          allVariablesValid,
          variableValidator,
          jinjaMode,
        );
      }
    }, [variableValidator]);

    // Re-highlight when template format changes (mustache ↔ jinja)
    useEffect(() => {
      const quill = quillRef.current;
      if (quill && allowVariables) {
        placeEditBolt(
          quill,
          appliedVariableData,
          theme,
          openVariableEditor,
          showEditEmbed,
          allVariablesValid,
          variableValidator,
          jinjaMode,
        );
      }
    }, [jinjaMode]);

    const onTextChange = (_, __, source) => {
      const quill = quillRef.current;
      if (source === "user" && allowVariables) {
        placeEditBolt(
          quill,
          appliedVariableData,
          theme,
          openVariableEditor,
          showEditEmbed,
          allVariablesValid,
          variableValidator,
          jinjaMode,
        );
      }
      if (source === "placeBlot") return;
      const blocks = getBlocks(quill);
      onPromptChange(blocks);
    };

    const onTextChangeRef = useRef(onTextChange);

    const onSelectionChangeRef = useRef(onSelectionChange);

    useLayoutEffect(() => {
      onTextChangeRef.current = onTextChange;
    });

    // The Quill handlers live outside React render, so they read the latest
    // values through refs.
    const getProvenance = useClipboardProvenance();
    const { enqueueSnackbar } = useSnackbar();
    const notifyRef = useRef(null);
    notifyRef.current = (reason) => {
      const message = OMISSION_MESSAGES[reason] || OMISSION_MESSAGES.invalid;
      enqueueSnackbar?.(message, { variant: "warning" });
    };
    const allowedMediaTypesRef = useRef(allowedMediaTypes);
    allowedMediaTypesRef.current = allowedMediaTypes;
    const embedCallbacksRef = useRef({});
    useLayoutEffect(() => {
      embedCallbacksRef.current = {
        handleRemoveImage,
        handleRemoveAudio,
        handleRemovePdf,
        setSelectedImage,
        openVariableEditor,
        readOnly: Boolean(disabled),
      };
      if (quillRef.current) {
        setEmbedCallbacks(quillRef.current, embedCallbacksRef.current);
      }
    });

    // `readOnly` is only read by the Quill constructor; keep the instance in
    // sync when the prop changes and re-render cards so mutating controls
    // appear/disappear with it.
    useEffect(() => {
      const quill = quillRef.current;
      if (!quill) return;
      quill.enable(!disabled);
      setEmbedCallbacks(quill, embedCallbacksRef.current);
      quill.root.querySelectorAll(`.${MEDIA_EMBED_CLASS}`).forEach((node) => {
        const blot = Quill.find(node, true);
        if (blot && typeof blot.renderCard === "function") blot.renderCard();
      });
    }, [disabled, quillRef]);

    useEffect(() => {
      const formats = [
        "color",
        "background",
        "ImageBlot",
        "AudioBlot",
        "PdfBlot",
        "bold",
      ];
      if (showEditEmbed) {
        formats.push("EditVariable");
      }
      const container = containerRef.current;
      const editorContainer = container.appendChild(
        container.ownerDocument.createElement("div"),
      );

      // const formats = ["color", "ImageBlot", "EditVariable"];

      const quill = new Quill(editorContainer, {
        theme: "snow",
        readOnly: disabled,
        modules: {
          toolbar: false,
          keyboard: { bindings: createKeyboardBindings() },
          clipboard: {
            matchers: [
              [
                Node.TEXT_NODE,
                (node, delta) => {
                  // Preserve leading whitespace (spaces, tabs) and non-newline whitespace
                  if (node.data.match(/[^\\n\\S]|\\t/)) {
                    const Delta = Quill.import("delta");
                    return new Delta().insert(node.data);
                  }
                  return delta;
                },
              ],
            ],
          },
          mention: {
            // RS-13: `aria-owns` names the mention list only while the list
            // is in the page (quill-mention sets it before the list exists).
            onOpen: () =>
              quillRef.current?.root?.setAttribute(
                "aria-owns",
                "quill-mention-list",
              ),
            onClose: () => quillRef.current?.root?.removeAttribute("aria-owns"),
            // Include . [ ] and digits for JSON path support (e.g., input.config.items[0].name)
            allowedChars: /^[A-Za-z0-9_.[[\]\sÅÄÖåäö]*$/,
            mentionDenotationChars: mentionDenotationChars || ["{{"],
            // Fix: Attach mention list to body instead of container
            ...(expandable && {
              positioningStrategy: "fixed",
            }),
            source: function (searchTerm, renderList) {
              if (!mentionEnabled) {
                renderList([], searchTerm);
                return;
              }

              const trimmedTerm = searchTerm.trim().toLowerCase();
              let matches = dropdownOptions;

              if (trimmedTerm.length > 0) {
                // Check if user is typing a dot after a column name (e.g., "input.")
                const lastDotIndex = trimmedTerm.lastIndexOf(".");

                if (lastDotIndex > 0) {
                  // User typed "columnName." - filter to JSON paths for that column
                  const baseColumn = trimmedTerm.substring(0, lastDotIndex);
                  const pathPart = trimmedTerm.substring(lastDotIndex + 1);

                  matches = dropdownOptions.filter((item) => {
                    if (!item.isJsonPath) return false;
                    const itemLower = item.value.toLowerCase();
                    // Match if starts with baseColumn. and (pathPart is empty or matches)
                    return (
                      itemLower.startsWith(baseColumn + ".") &&
                      (pathPart.length === 0 || itemLower.includes(trimmedTerm))
                    );
                  });
                } else {
                  // Normal search - include both base columns and matching JSON paths
                  matches = dropdownOptions.filter((item) =>
                    item.value.toLowerCase().includes(trimmedTerm),
                  );
                }
              }

              renderList(matches, searchTerm);
            },
            renderItem(item) {
              if (!mentionEnabled) return "";
              // Style JSON paths with a different color to distinguish them
              if (item.isJsonPath) {
                return `<span style="color: var(--primary-main)">${item.value}</span>`;
              }
              // Add indicator for JSON-type columns that have expandable paths
              if (item.dataType === "json") {
                return `${item.value} <span style="color: #999; font-size: 10px;">{ }</span>`;
              }
              return `${item.value}`;
            },
            onSelect(item) {
              if (!mentionEnabled) return;

              // Allow custom handler (e.g. for Jinja {% %} blocks)
              if (onMentionSelect) {
                onMentionSelect(item, quillRef?.current, dropdownOptions);
                return;
              }

              const quill = quillRef?.current;

              const cursorPosition = quill.getSelection(true).index;
              const textBefore = quill.getText(0, cursorPosition);
              // Updated pattern to match JSON paths: {{input.path.to.value or {{input test
              // eslint-disable-next-line no-useless-escape
              const match = textBefore.match(/{{[\w.\s\[\]]*$/);

              if (match) {
                const startIndex = cursorPosition - match[0].length;
                const textAfter = quill.getText(cursorPosition, 2);
                const hasClosingBraces = textAfter === "}}";
                const deleteLength =
                  match[0].length + (hasClosingBraces ? 2 : 0);

                quill.deleteText(startIndex, deleteLength);
                const isValid = dropdownOptions.some(
                  (v) => v.value.toLowerCase() === item.value.toLowerCase(),
                );

                quill.insertText(
                  startIndex,
                  `{{${item?.value}}}`,
                  {
                    color: isValid
                      ? "var(--mention-valid-color)"
                      : "var(--mention-invalid-color)",
                  },
                  "user",
                );
                quill.setSelection(startIndex + item?.value?.length + 4);
              }
            },
          },
        },
        formats,
        placeholder: placeholder,
      });
      quill.root.setAttribute("spellcheck", false);
      quill.root.removeAttribute("aria-owns");

      quillRef.current = quill;
      setEmbedCallbacks(quill, embedCallbacksRef.current);

      const clipboardHandlers = createPromptClipboardHandlers({
        quill,
        getProvenance,
        getAllowedMediaTypes: () => allowedMediaTypesRef.current,
        notify: (reason) => notifyRef.current?.(reason),
        makeId: getRandomId,
      });
      clipboardHandlers.attach();

      const detachCardSelection = attachCardSelection(quill);

      if (typeof inputRef === "function") {
        setTimeout(() => {
          inputRef({
            focus: () => {
              const quill = quillRef?.current;
              const containerEl = containerRef?.current;

              if (!quill) return;

              const range = quill.getSelection();
              const length = quill.getLength();

              quill.focus();

              if (!range) {
                quill.setSelection(length, 0);
              } else {
                quill.setSelection(range.index, range.length);
              }

              // Scroll container into view after focusing
              if (containerEl) {
                setTimeout(() => {
                  containerEl.scrollIntoView({
                    behavior: "smooth",
                    block: "center", // or "start" depending on your layout
                  });
                }, 20); // delay to allow focus/render updates
              }
            },
          });
        }, 0);
      }

      if (defaultValueRef.current) {
        quill.setContents(defaultValueRef.current);
      }

      quill.on(Quill.events.TEXT_CHANGE, (...args) => {
        onTextChangeRef.current?.(...args);
        // silent caret moves after delete/paste emit no selection-change
        syncSelectedEmbeds(quill, quill.getSelection());
      });

      quill.on(Quill.events.SELECTION_CHANGE, (...args) => {
        syncSelectedEmbeds(quill, args[0]);
        onSelectionChangeRef.current?.(...args);
      });

      if (allowVariables) {
        placeEditBolt(
          quill,
          appliedVariableData,
          theme,
          openVariableEditor,
          showEditEmbed,
          allVariablesValid,
          variableValidator,
          jinjaMode,
        );
      }
      // Undo goes back to the text the editor opened with. Quill keeps loading
      // it as a step too, and undoing that one emptied the message, which is
      // then saved without its text.
      quill.history.clear();

      return () => {
        // Close mention dropdown before unmounting to prevent orphaned DOM elements
        const mentionModule = quillRef.current?.getModule("mention");
        if (mentionModule) {
          mentionModule.hideMentionList();
        }

        clipboardHandlers.detach();
        detachCardSelection();

        // Unmount the React roots of cards and variable chips still in the
        // document; clearing innerHTML alone never detaches their blots.
        quill.scroll
          .descendants((blot) => typeof blot.unmountCard === "function")
          .forEach((blot) => blot.unmountCard());

        quillRef.current = null;
        container.innerHTML = "";

        if (typeof inputRef === "function") {
          inputRef(null); // clean up
        }
      };
    }, [quillRef, placeholder]);

    useEffect(() => {
      const quill = quillRef?.current;
      if (!quill) return;

      const mentionModule = quill.getModule("mention");
      if (!mentionModule) return;

      // Update the mention source dynamically
      mentionModule.options.source = function (searchTerm, renderList) {
        if (!mentionEnabled) {
          renderList([], searchTerm);
          return;
        }

        const matches =
          searchTerm.trim().length === 0
            ? dropdownOptions
            : dropdownOptions.filter((item) =>
                item.value
                  .toLowerCase()
                  .includes(searchTerm.trim().toLowerCase()),
              );

        renderList(matches, searchTerm);
      };

      // Update renderItem if needed
      mentionModule.options.renderItem = (item) =>
        mentionEnabled ? `${item.value}` : "";
    }, [dropdownOptions, mentionEnabled, quillRef]);

    return (
      <div
        className={`prompt-editor-wrapper ${!expandable && "responsive-container"}`}
      >
        {label ? (
          <label className="floating-label">
            {typeof label === "boolean" ? "Prompt" : `${label} Prompt`}
          </label>
        ) : null}

        <Box
          className="prompt-editor-card"
          ref={containerRef}
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "4px",
            padding: "12px 16px",
            width: "100%",
            ...(expandable ? expandableCSS : {}),
            ...sx,
          }}
        >
          {/* Your content here */}
        </Box>
      </div>
    );
  },
);

PromptEditor.displayName = "PromptEditor";

PromptEditor.propTypes = {
  placeholder: PropTypes.string,
  appliedVariableData: PropTypes.object,
  prompt: PropTypes.array,
  onPromptChange: PropTypes.func,
  openVariableEditor: PropTypes.func,
  onSelectionChange: PropTypes.func,
  setSelectedImage: PropTypes.func,
  dropdownOptions: PropTypes.array,
  showEditEmbed: PropTypes.bool,
  mentionEnabled: PropTypes.bool,
  mentionDenotationChars: PropTypes.array,
  onMentionSelect: PropTypes.func,
  allowVariables: PropTypes.bool,
  // A ref object or a callback ref (both handled in the effect).
  inputRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
  disabled: PropTypes.bool,
  expandable: PropTypes.bool,
  // true renders the plain "Prompt" label.
  label: PropTypes.oneOfType([PropTypes.string, PropTypes.bool]),
  sx: PropTypes.object,
  allVariablesValid: PropTypes.bool,
  variableValidator: PropTypes.func,
  jinjaMode: PropTypes.bool,
  allowedMediaTypes: PropTypes.arrayOf(PropTypes.oneOf(ALL_MEDIA_KINDS)),
};

export default PromptEditor;
