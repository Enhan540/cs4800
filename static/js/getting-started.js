"use strict";

// Keeps the getting-started checklist current without a reload, and when the last
// step is done, shows 4/4, celebrates, and wipes the checklist away.
(() => {
  const script = document.currentScript || document.querySelector("script[data-status-url]");
  const statusUrl = script && script.dataset.statusUrl;
  const container = document.querySelector("[data-getting-started]");
  if (!statusUrl || !container) return;

  const reduced = Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  let finishing = false;
  let inflight = false;
  let poll = null;
  let pending = null;

  function render(status) {
    container.querySelectorAll("[data-step]").forEach((item) => {
      const step = status.steps.find((entry) => entry.key === item.dataset.step);
      if (!step) return;
      item.querySelector("[data-gs-mark]").textContent = step.done ? "✓" : "○";
      item.querySelector("[data-gs-sr]").textContent = step.done ? "Done: " : "To do: ";
      item.querySelector("[data-gs-action]").hidden = step.done;
    });
    const card = container.querySelector('[data-gs-summary="card"]');
    if (card) card.textContent = `${status.done_count} of ${status.total} steps done`;
    const popup = container.querySelector('[data-gs-summary="popup"]');
    if (popup) popup.textContent = `Getting started · ${status.done_count}/${status.total}`;
  }

  async function finish() {
    if (finishing) return;
    finishing = true;
    clearInterval(poll);
    const note = container.querySelector("[data-gs-note]");
    if (note) { note.setAttribute("role", "status"); note.hidden = false; }
    if (container.tagName === "DETAILS") container.open = true;
    // Save the dismissal now, so it stays gone even if they navigate away mid-animation.
    const hideUrl = container.querySelector('form[action$="/hide"]')?.action;
    if (hideUrl) {
      fetch(hideUrl, { method: "POST", headers: { "X-Requested-With": "XMLHttpRequest", Accept: "application/json" } }).catch(() => {});
    }
    if (!container.animate) { await wait(1500); container.remove(); return; }
    if (!reduced) {
      container.animate([
        { transform: "scale(1)", backgroundColor: "#ffffff", boxShadow: "0 0 0 0 rgba(76, 194, 127, .55)" },
        { transform: "scale(1.04)", backgroundColor: "#e7f8ee", boxShadow: "0 0 0 14px rgba(76, 194, 127, 0)" },
        { transform: "scale(1)", backgroundColor: "#e7f8ee", boxShadow: "0 0 0 0 rgba(76, 194, 127, 0)" },
      ], { duration: 900, easing: "ease-out", fill: "forwards" });
    }
    await wait(reduced ? 1500 : 2200);
    const style = getComputedStyle(container);
    const height = container.getBoundingClientRect().height;
    container.style.overflow = "hidden";
    const wipe = container.animate([
      { height: `${height}px`, opacity: 1, marginBottom: style.marginBottom, paddingTop: style.paddingTop, paddingBottom: style.paddingBottom },
      { height: "0px", opacity: 0, marginBottom: "0px", paddingTop: "0px", paddingBottom: "0px" },
    ], { duration: reduced ? 250 : 600, easing: "ease-in-out", fill: "forwards" });
    await wipe.finished.catch(() => {});
    container.remove();
  }

  async function refresh() {
    if (finishing || inflight || document.hidden) return;
    inflight = true;
    try {
      const response = await fetch(statusUrl, { headers: { Accept: "application/json" }, cache: "no-store", credentials: "same-origin" });
      if (!response.ok) return;
      const status = await response.json();
      if (status.hidden) { clearInterval(poll); container.remove(); return; }
      render(status);
      if (status.complete) finish();
    } catch (error) {
      // Offline or signed out: leave the checklist as it is.
    } finally {
      inflight = false;
    }
  }

  const soon = (delay = 400) => { clearTimeout(pending); pending = setTimeout(refresh, delay); };

  // Refresh shortly after any same-page change (adding availability, creating a group, and so on).
  const originalFetch = window.fetch;
  window.fetch = function (input, options) {
    const promise = originalFetch.apply(this, arguments);
    try {
      const url = new URL(input instanceof Request ? input.url : input, window.location.href);
      const method = String((options && options.method) || (input instanceof Request && input.method) || "GET").toUpperCase();
      if (url.origin === window.location.origin && method !== "GET" && method !== "HEAD" && !url.pathname.startsWith("/account/getting-started")) {
        promise.then(() => soon(), () => {});
      }
    } catch (error) {
      // Never let the checklist interfere with the page's own requests.
    }
    return promise;
  };

  document.addEventListener("visibilitychange", () => { if (!document.hidden) soon(100); });
  window.addEventListener("focus", () => soon(100));

  if (container.dataset.complete === "true") {
    finish();
  } else {
    poll = setInterval(refresh, 20000);
  }
})();
