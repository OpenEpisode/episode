import { escHtml } from "./dom.js";
import { activateModal } from "./modal.js";

let activeDialog = null;
let deactivateDialog = null;

function ensureHost() {
  let host = document.getElementById("dialog-host");
  if (!host) {
    host = document.createElement("div");
    host.id = "dialog-host";
    document.body.appendChild(host);
  }
  return host;
}

export function closeDialog() {
  if (!activeDialog) return;
  // Restore focus and the page before the overlay disappears.
  deactivateDialog?.();
  deactivateDialog = null;
  activeDialog.remove();
  activeDialog = null;
}

export function openDialog({
  title,
  subtitle = "",
  content,
  submitLabel = "Save",
  danger = false,
  wide = false,
  onSubmit,
}) {
  closeDialog();
  const host = ensureHost();
  const overlay = document.createElement("div");
  overlay.className = "dialog-overlay";
  overlay.innerHTML = `
    <div class="dialog-backdrop" data-dialog-close></div>
    <section class="dialog ${wide ? "dialog-wide" : ""}" role="dialog" aria-modal="true" aria-labelledby="dialog-title"${subtitle ? ' aria-describedby="dialog-subtitle"' : ""}>
      <header class="dialog-header">
        <div><h2 id="dialog-title">${escHtml(title)}</h2>${subtitle ? `<p id="dialog-subtitle">${escHtml(subtitle)}</p>` : ""}</div>
        <button type="button" class="icon-button" data-dialog-close aria-label="Close">×</button>
      </header>
      <form class="dialog-form">
        <div class="dialog-body">${content}</div>
        <div class="form-error hidden" role="alert"></div>
        <footer class="dialog-footer">
          <button type="button" class="button button-ghost" data-dialog-close>Cancel</button>
          <button type="submit" class="button ${danger ? "button-danger" : "button-primary"}">${escHtml(submitLabel)}</button>
        </footer>
      </form>
    </section>`;
  host.appendChild(overlay);
  activeDialog = overlay;
  overlay.querySelectorAll("[data-dialog-close]").forEach(button => {
    button.addEventListener("click", closeDialog);
  });
  const form = overlay.querySelector("form");
  // While a request is in flight Escape does nothing, so a slow save is never
  // abandoned half-way and the operator never loses track of its outcome.
  let submitting = false;
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const submit = form.querySelector('[type="submit"]');
    const error = form.querySelector(".form-error");
    submitting = true;
    form.setAttribute("aria-busy", "true");
    submit.disabled = true;
    error.classList.add("hidden");
    try {
      await onSubmit(new FormData(form), form);
    } catch (exception) {
      error.textContent = exception.message;
      error.classList.remove("hidden");
      submit.disabled = false;
    } finally {
      submitting = false;
      form.removeAttribute("aria-busy");
    }
  });
  // First field when there is one. A confirmation-only dialog has no field, so
  // focus goes to the safe action: Cancel when the action is destructive, the
  // primary button otherwise.
  const field = form.querySelector("input:not([type=hidden]), select, textarea");
  const primary = form.querySelector('[type="submit"]');
  const cancel = form.querySelector(".dialog-footer [data-dialog-close]");
  deactivateDialog = activateModal(overlay.querySelector(".dialog"), {
    initialFocus: field || (danger ? cancel : primary) || primary,
    onEscape: closeDialog,
    canClose: () => !submitting,
  });
  return overlay;
}

export function confirmDialog({ title, message, confirmLabel = "Delete", onConfirm }) {
  return openDialog({
    title,
    content: `<p class="dialog-message">${escHtml(message)}</p>`,
    submitLabel: confirmLabel,
    danger: true,
    onSubmit: onConfirm,
  });
}

export function notify(message, tone = "success") {
  let host = document.getElementById("toast-host");
  if (!host) {
    host = document.createElement("div");
    host.id = "toast-host";
    host.className = "toast-host";
    // index.html ships this region so the first message is announced; this is the fallback.
    host.setAttribute("role", "status");
    host.setAttribute("aria-live", "polite");
    // Status messages must stay announced while a modal is open.
    host.dataset.modalExempt = "";
    document.body.appendChild(host);
  }
  const toast = document.createElement("div");
  toast.className = `toast toast-${tone}`;
  // A failure interrupts; a success waits its turn.
  if (tone === "warning" || tone === "error") toast.setAttribute("role", "alert");
  toast.textContent = message;
  host.appendChild(toast);
  setTimeout(() => toast.classList.add("toast-visible"), 10);
  setTimeout(() => {
    toast.classList.remove("toast-visible");
    setTimeout(() => toast.remove(), 200);
  }, 4200);
}
