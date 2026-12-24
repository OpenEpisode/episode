// Off-canvas navigation sheet (EPI-18). Below the desktop breakpoint the sidebar
// is a sheet that slides over the page. It follows the shared modal contract
// while open, and while closed it is inert so its off-screen links are not in
// the Tab order.
import { activateModal } from "./modal.js";

export function createMobileNav({ sidebar, overlay, toggle, mediaQuery, activate = activateModal }) {
  let open = false;
  let deactivate = null;

  function setClosedState() {
    const offCanvas = mediaQuery.matches;
    if (offCanvas && !open) {
      sidebar.setAttribute("inert", "");
      sidebar.setAttribute("aria-hidden", "true");
    } else {
      sidebar.removeAttribute("inert");
      sidebar.removeAttribute("aria-hidden");
    }
  }

  function render() {
    sidebar.classList.toggle("open", open);
    overlay.classList.toggle("hidden", !open);
    toggle.setAttribute("aria-expanded", String(open));
    toggle.setAttribute("aria-label", open ? "Close navigation" : "Open navigation");
    document.body.style.overflow = open ? "hidden" : "";
  }

  function close() {
    if (!open) return;
    open = false;
    deactivate?.();
    deactivate = null;
    render();
    setClosedState();
    toggle.focus();
  }

  function openSheet() {
    if (open || !mediaQuery.matches) return;
    open = true;
    render();
    sidebar.removeAttribute("inert");
    sidebar.removeAttribute("aria-hidden");
    deactivate = activate(sidebar, {
      initialFocus: sidebar.querySelector("nav a.active, nav a"),
      onEscape: close,
    });
  }

  function onViewportChange() {
    // Growing past the breakpoint turns the sheet back into a fixed sidebar.
    if (!mediaQuery.matches && open) close();
    setClosedState();
  }

  mediaQuery.addEventListener?.("change", onViewportChange);
  render();
  setClosedState();

  return {
    toggle: () => (open ? close() : openSheet()),
    open: openSheet,
    close,
    sync: onViewportChange,
    isOpen: () => open,
  };
}
