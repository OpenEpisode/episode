export const $ = (selector, parent = document) => parent.querySelector(selector);
export const $$ = (selector, parent = document) => [...parent.querySelectorAll(selector)];

export function escHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

// CSS attribute-selector boundary: quote a value for use inside [name="..."].
// HTML escaping is the wrong tool here; a selector needs backslash escapes.
export function cssString(value) {
  return String(value ?? "").replace(/[\\"]/g, "\\$&").replace(/\n/g, "\\a ").replace(/\r/g, "\\d ");
}

// Class-name boundary: reduce a data-derived suffix to characters that are safe
// in a class attribute and a CSS selector. Use escHtml for the visible text.
export function classToken(value) {
  return String(value ?? "").toLowerCase().replace(/[^a-z0-9_-]/g, "");
}

// URL boundary: allow only same-page, relative, http and https targets. Anything
// else (javascript:, data:, vbscript:, protocol-relative hosts) becomes "#".
// Escape the result with escHtml when it is placed in an attribute.
export function safeUrl(value) {
  const text = String(value ?? "").trim();
  if (!text) return "#";
  // Browsers ignore tabs and newlines inside a scheme, so remove them first.
  const compact = text.replace(/[\u0000-\u0020]+/g, "");
  if (/^(https?:|\/(?!\/)|#|\?|\.{1,2}\/)/i.test(compact)) return text;
  if (/^[a-z][a-z0-9+.-]*:/i.test(compact) || compact.startsWith("//")) return "#";
  return text;
}

// Delegated behaviour. Markup carries data in attributes (escaped for the
// attribute context) and never inside inline handler code, so no value from the
// API reaches a JavaScript context.
export function handleImageError(image) {
  const data = image.dataset || {};
  if (data.fallbackSrc) {
    const fallback = data.fallbackSrc;
    delete image.dataset.fallbackSrc;
    image.src = safeUrl(fallback);
  } else if ("fallbackHide" in data) {
    image.hidden = true;
  }
}

// Returns true when the click was handled. Only registered action names run.
export function handleDelegatedClick(event, actions, navigate) {
  const target = event.target?.closest?.("[data-action],[data-href]");
  if (!target) return false;
  const { action, href, id } = target.dataset;
  if (action) {
    if (!Object.hasOwn(actions, action)) return false;
    actions[action](id);
    return true;
  }
  navigate(safeUrl(href));
  return true;
}

export function installDelegates(actions) {
  document.addEventListener("error", event => {
    if (event.target?.matches?.("img[data-fallback-src],img[data-fallback-hide]")) {
      handleImageError(event.target);
    }
  }, true);
  document.addEventListener("click", event => {
    handleDelegatedClick(event, actions, url => { location.href = url; });
  });
}
