import { readFile } from "node:fs/promises";

export const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");

const read = name =>
  readFile(new URL(`../../src/episode/ui/${name}`, import.meta.url), "utf8");

/**
 * Data URL of the real retention-preview.js. Its api and dialog imports are replaced with the
 * caller's stubs; dom.js and format.js load for real so rendered text is what users see.
 */
export async function retentionPreviewModuleUrl({ apiUrl, dialogsUrl }) {
  const [dom, format, source] = await Promise.all([
    read("dom.js"),
    read("format.js"),
    read("retention-preview.js"),
  ]);
  return moduleUrl(
    source
      .replace('"./api.js"', JSON.stringify(apiUrl))
      .replace('"./dialogs.js"', JSON.stringify(dialogsUrl))
      .replace('"./dom.js"', JSON.stringify(moduleUrl(dom)))
      .replace('"./format.js"', JSON.stringify(moduleUrl(format))),
  );
}

/** Source of an `openDialog` stub that records its options and exposes a fake dialog body. */
export const openDialogStub = key => `
  export function openDialog(options) {
    const listeners = {};
    const body = {
      innerHTML: options.content,
      addEventListener(type, handler) { listeners[type] = handler; },
    };
    const submit = { disabled: false };
    globalThis.${key} = { options, body, submit, listeners };
    return {
      querySelector(selector) {
        if (selector === ".dialog-body") return body;
        if (selector === '[type="submit"]') return submit;
        return null;
      },
    };
  }
`;
