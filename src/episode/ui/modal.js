// Shared modal contract (EPI-18). Every modal surface (dialogs, the evidence
// carousel, the delivery viewer, the mobile navigation sheet) activates through
// activateModal so keyboard behaviour is the same everywhere:
//
//  - focus moves into the modal when it opens, and returns to the element that
//    opened it when it closes;
//  - Tab and Shift+Tab cycle inside the modal;
//  - Escape closes the top-most modal, unless its canClose() says it must not
//    (a dialog with a request in flight);
//  - the rest of the page is inert and hidden from assistive technology while a
//    modal is open;
//  - body.dialog-open is set while any modal is open, which the timeline
//    shortcuts and the stylesheet both read.
//
// Elements that must stay available while a modal is open (the toast area, so a
// status message is still announced) opt out with data-modal-exempt.

const FOCUSABLE = [
  "a[href]",
  "button:not([disabled])",
  "input:not([type=hidden]):not([disabled])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

const stack = [];
let listening = false;

function isVisible(element) {
  if (element.hidden) return false;
  if (typeof element.getClientRects === "function" && element.getClientRects().length === 0) return false;
  return true;
}

/** Focusable, visible elements inside `root`, in document order. */
export function focusableWithin(root) {
  return [...root.querySelectorAll(FOCUSABLE)].filter(isVisible);
}

export function isModalOpen() {
  return stack.length > 0;
}

function setInert(root) {
  const record = [];
  let top = root;
  while (top.parentElement && top.parentElement !== document.body) top = top.parentElement;
  // A static modal (the carousel) may already be inert because another modal was
  // open when it was created; it must be live while it is the active one.
  if (top.hasAttribute("inert") || top.getAttribute("aria-hidden") === "true") {
    record.push({
      element: top,
      inert: top.hasAttribute("inert"),
      ariaHidden: top.getAttribute("aria-hidden"),
    });
    top.removeAttribute("inert");
    top.removeAttribute("aria-hidden");
  }
  for (const sibling of [...document.body.children]) {
    if (sibling === top || sibling.dataset?.modalExempt !== undefined) continue;
    // Remember the previous state so a modal never un-hides something that was
    // already hidden (for example a closed navigation sheet).
    record.push({
      element: sibling,
      inert: sibling.hasAttribute("inert"),
      ariaHidden: sibling.getAttribute("aria-hidden"),
    });
    sibling.setAttribute("inert", "");
    sibling.setAttribute("aria-hidden", "true");
  }
  return record;
}

function restoreInert(record) {
  for (const { element, inert, ariaHidden } of record) {
    // The modal's own container goes back to what it was before (inert if a
    // modal beneath it still owns the page); everything else the modal made
    // inert returns to its earlier state.
    if (inert) element.setAttribute("inert", "");
    else element.removeAttribute("inert");
    if (ariaHidden === null) element.removeAttribute("aria-hidden");
    else element.setAttribute("aria-hidden", ariaHidden);
  }
}

function onKeydown(event) {
  const modal = stack.at(-1);
  if (!modal) return;
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    if (modal.canClose() && modal.onEscape) modal.onEscape();
    return;
  }
  if (event.key !== "Tab") return;
  const items = focusableWithin(modal.root);
  if (!items.length) {
    event.preventDefault();
    modal.root.focus?.();
    return;
  }
  const first = items[0];
  const last = items.at(-1);
  const active = document.activeElement;
  if (!modal.root.contains(active)) {
    event.preventDefault();
    first.focus();
  } else if (event.shiftKey && (active === first || active === modal.root)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && active === last) {
    event.preventDefault();
    first.focus();
  }
}

function syncBodyState() {
  document.body.classList.toggle("dialog-open", stack.length > 0);
}

/**
 * Make `root` the active modal.
 * @param {HTMLElement} root the modal element (also the focus fallback; it is
 *   given tabindex=-1 when it is not natively focusable)
 * @param {{initialFocus?: HTMLElement|null, onEscape?: () => void, canClose?: () => boolean}} options
 * @returns {() => void} deactivate: removes the modal and restores focus
 */
export function activateModal(root, { initialFocus = null, onEscape = null, canClose = () => true } = {}) {
  const invoker = document.activeElement && document.activeElement !== document.body
    ? document.activeElement
    : null;
  if (!root.hasAttribute("tabindex")) root.setAttribute("tabindex", "-1");
  const modal = { root, invoker, onEscape, canClose, inert: setInert(root), done: false };
  stack.push(modal);
  if (!listening) {
    document.addEventListener("keydown", onKeydown, true);
    listening = true;
  }
  syncBodyState();
  (initialFocus || focusableWithin(root)[0] || root).focus();

  return function deactivate() {
    if (modal.done) return;
    modal.done = true;
    const index = stack.indexOf(modal);
    if (index !== -1) stack.splice(index, 1);
    restoreInert(modal.inert);
    syncBodyState();
    if (!stack.length && listening) {
      document.removeEventListener("keydown", onKeydown, true);
      listening = false;
    }
    // Back to what opened the modal, or to the page content if that is gone.
    if (invoker?.isConnected !== false && invoker?.focus) {
      invoker.focus();
    } else {
      const fallback = document.querySelector("#view-content, main");
      if (fallback) {
        if (!fallback.hasAttribute("tabindex")) fallback.setAttribute("tabindex", "-1");
        fallback.focus();
      }
    }
  };
}
