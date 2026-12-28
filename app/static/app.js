/* Small progressive enhancements – the app works without JS except for HTMX actions. */
(() => {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  let lockedY = null;

  // phone: once the page is scrolled, page tools (filter button …) appear in the header next to the title.
  // The header itself keeps its height.
  const body = document.body;
  const onScroll = () => {
    if (lockedY !== null) return;  // a sheet pinned the body: scrollY is 0 then, keep the state
    const y = window.scrollY;
    if (y > 28) body.classList.add("is-compact");
    else if (y < 8) body.classList.remove("is-compact");
  };
  window.addEventListener("scroll", onScroll, { passive: true });

  // "search" in the compact header: back to the top, focus the search field
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-scroll-top]");
    if (!b) return;
    const field = $(b.dataset.scrollTop);
    window.scrollTo({ top: 0, behavior: "smooth" });
    field?.focus({ preventScroll: true });
  });

  // hero carousel: scroll-snap + dots + autoplay
  $$("[data-carousel]").forEach((root) => {
    const track = $(".hero-track", root);
    const dots = $$(".hero-dots button", root);
    if (!track || dots.length < 2) return;
    let idx = 0, timer;
    const go = (i) => { idx = (i + dots.length) % dots.length; track.scrollTo({ left: idx * track.clientWidth, behavior: "smooth" }); };
    const play = () => { clearInterval(timer); timer = setInterval(() => go(idx + 1), 7000); };
    dots.forEach((d, i) => d.addEventListener("click", () => { go(i); play(); }));
    track.addEventListener("scroll", () => {
      const i = Math.round(track.scrollLeft / track.clientWidth);
      if (i !== idx) idx = i;
      dots.forEach((d, j) => d.classList.toggle("active", j === i));
    }, { passive: true });
    track.addEventListener("pointerdown", () => clearInterval(timer));
    play();
  });

  // row scroll buttons
  $$("[data-scroller]").forEach((root) => {
    const track = $(".scroller-track", root);
    const prev = $(".scroll-btn.prev", root), next = $(".scroll-btn.next", root);
    const update = () => {
      prev.hidden = track.scrollLeft < 8;
      next.hidden = track.scrollLeft + track.clientWidth >= track.scrollWidth - 8;
    };
    [prev, next].forEach((b) => b.addEventListener("click", () =>
      track.scrollBy({ left: Number(b.dataset.dir) * track.clientWidth * 0.85, behavior: "smooth" })));
    track.addEventListener("scroll", update, { passive: true });
    update();
  });

  // page scroll lock while a sheet is open. iOS Safari ignores overflow:hidden on <body>,
  // so the body is pinned with position:fixed and the scroll position restored afterwards.
  const lockScroll = () => {
    if (lockedY !== null) return;
    lockedY = window.scrollY;
    Object.assign(document.body.style, { position: "fixed", top: -lockedY + "px", left: "0", right: "0", overflow: "hidden" });
  };
  const unlockScroll = () => {
    if (lockedY === null) return;
    Object.assign(document.body.style, { position: "", top: "", left: "", right: "", overflow: "" });
    window.scrollTo(0, lockedY);
    lockedY = null;
  };

  // bottom sheet / side panel
  document.addEventListener("click", (e) => {
    const open = e.target.closest("[data-sheet-open]");
    if (open) {
      const sheet = document.getElementById(open.dataset.sheetOpen);
      sheet?.classList.add("open"); sheet?.setAttribute("aria-hidden", "false");
      lockScroll();
    }
    if (e.target.closest("[data-sheet-close]")) {
      const sheet = e.target.closest(".sheet");
      sheet?.classList.remove("open"); sheet?.setAttribute("aria-hidden", "true");
      unlockScroll();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") $$(".sheet.open").forEach((s) => { s.classList.remove("open"); unlockScroll(); });
  });

  // range inputs: live value + filled track
  const syncRange = (r) => {
    const out = r.closest(".field")?.querySelector("output");
    if (out) out.textContent = r.value;
    const pct = ((r.value - r.min) / (r.max - r.min)) * 100;
    r.style.setProperty("--fill", pct + "%");
  };
  document.addEventListener("input", (e) => {
    if (e.target.matches("input[type=range]")) syncRange(e.target);
    const w = e.target.closest("[data-weights]");
    if (w) {
      const [a, b] = $$("input[type=range]", w).map((x) => Number(x.value) || 0.01);
      $(".wb-imdb", w).style.flex = a; $(".wb-rt", w).style.flex = b;
    }
  });
  const initRanges = (root) => $$("input[type=range]", root).forEach(syncRange);
  initRanges(document);

  // toggles that dim a section
  document.addEventListener("change", (e) => {
    const t = e.target.closest("[data-toggle-target]");
    if (t) $(t.dataset.toggleTarget)?.classList.toggle("is-off", !t.checked);
  });

  // back button: return to the previous page of this app (keeps search, filters and scroll position);
  // opened directly (bookmark, new tab) -> the href fallback
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-back]");
    if (!b) return;
    let sameOrigin = false;
    try {
      const ref = new URL(document.referrer);
      // referrer = this page itself after a form post (manual match) -> history.back() would stay here
      sameOrigin = ref.origin === location.origin && ref.pathname !== location.pathname;
    } catch (_) {}
    if (sameOrigin && history.length > 1) { e.preventDefault(); history.back(); }
  });

  // season tabs
  document.addEventListener("click", (e) => {
    const tab = e.target.closest("[data-season-tab]");
    if (!tab) return;
    $$("[data-season-tab]").forEach((t) => t.classList.toggle("active", t === tab));
    $$("[data-season]").forEach((l) => (l.hidden = l.dataset.season !== tab.dataset.seasonTab));
  });

  // toasts disappear by themselves
  const arm = (t) => { if (t.dataset.armed) return; t.dataset.armed = 1; setTimeout(() => { t.classList.add("out"); setTimeout(() => t.remove(), 320); }, 4200); };
  $$(".toast").forEach(arm);
  new MutationObserver(() => $$(".toast").forEach(arm)).observe($("#toasts") || document.body, { childList: true });

  // polled blocks (download list, status) are replaced every few seconds: keep expanded <details> open
  let keepOpen = new Set();
  document.addEventListener("htmx:beforeSwap", (e) => {
    keepOpen = new Set($$("details[data-keep]", e.detail.target).filter((d) => d.open).map((d) => d.dataset.keep));
  });
  document.addEventListener("htmx:afterSwap", (e) => {
    initRanges(e.target);
    $$("details[data-keep]", e.detail.target).forEach((d) => { if (keepOpen.has(d.dataset.keep)) d.open = true; });
  });

  // settings: the save bar only shows up once something was changed
  $$("[data-dirty-form]").forEach((form) => {
    let resetting = false;
    const mark = () => { if (!resetting) form.classList.add("is-dirty"); };
    form.addEventListener("input", mark);
    form.addEventListener("change", mark);
    form.addEventListener("submit", () => form.classList.remove("is-dirty"));
    // "Verwerfen": the browser restores the values after this event – then sync sliders, toggles and preview
    form.addEventListener("reset", () => setTimeout(() => {
      resetting = true;
      $$("input[type=range], [data-toggle-target]", form).forEach((el) => {
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
      resetting = false;
      form.classList.remove("is-dirty");
    }));
  });

  // settings: highlight the section in view in the chip bar
  $$("[data-spy]").forEach((nav) => {
    const links = $$("a[href^='#']", nav);
    const sections = links.map((a) => $(a.getAttribute("href"))).filter(Boolean);
    const set = (id) => links.forEach((a) => {
      const on = a.getAttribute("href") === "#" + id;
      // scroll only the chip bar (scrollIntoView would also stop the page's momentum scrolling on iOS)
      if (on && !a.classList.contains("active")) nav.scrollTo({ left: a.offsetLeft - (nav.clientWidth - a.offsetWidth) / 2, behavior: "smooth" });
      a.classList.toggle("active", on);
    });
    const io = new IntersectionObserver((entries) => {
      const vis = entries.filter((en) => en.isIntersecting).sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
      if (vis[0]) set(vis[0].target.id);
    }, { rootMargin: "-30% 0px -60% 0px" });
    sections.forEach((s) => io.observe(s));
  });

  // polled blocks (settings → status): an unchanged response is not swapped at all, and a changed one keeps
  // the scroll position of its lists/tables and which <details> are open – otherwise both reset every few seconds
  const KEEP = "details, .review-list, .api-table-wrap, [data-keep-scroll]";
  const snapshot = (root) => {
    const seen = {};
    return $$(KEEP, root).map((el) => {
      // htmx marks freshly swapped elements with htmx-* classes – leave those out of the key
      const key = el.tagName + "." + [...el.classList].filter((c) => !c.startsWith("htmx-")).join(".");
      seen[key] = (seen[key] || 0) + 1;
      return { key: key + "#" + seen[key], open: el.open, top: el.scrollTop, left: el.scrollLeft };
    });
  };
  document.addEventListener("htmx:beforeSwap", (e) => {
    const t = e.detail.target;
    if (!t || !t.matches("[data-keep-state]")) return;
    const html = e.detail.serverResponse;
    if (html === t._lastHtml) { e.detail.shouldSwap = false; return; }
    t._lastHtml = html;
    t._state = snapshot(t);
  });
  document.addEventListener("htmx:afterSwap", (e) => {
    const t = e.target;
    if (!t.matches || !t.matches("[data-keep-state]") || !t._state) return;
    const old = new Map(t._state.map((s) => [s.key, s]));
    snapshot(t).forEach((s, i) => {
      const prev = old.get(s.key);
      const el = $$(KEEP, t)[i];
      if (!prev || !el) return;
      if (el.tagName === "DETAILS") el.open = prev.open;
      el.scrollTop = prev.top; el.scrollLeft = prev.left;
    });
    t._state = null;
  });
  // confirmation dialog: open once its content is loaded, close after the action, on "Abbrechen" or a tap outside.
  // It lives outside the polled blocks, so a list refresh cannot remove it while it is open.
  const dialog = $("#dialog");
  document.addEventListener("htmx:afterSwap", (e) => {
    if (e.detail.target.id === "dialog-body" && !dialog.open) dialog.showModal();
  });
  dialog?.addEventListener("click", (e) => { if (e.target === dialog || e.target.closest("[data-dialog-close]")) dialog.close(); });
  document.addEventListener("htmx:afterRequest", (e) => {
    if (dialog?.contains(e.detail.elt)) dialog.close();
  });
  document.addEventListener("htmx:sendError", (e) => {
    if (dialog?.contains(e.detail.elt)) $("#toasts")?.insertAdjacentHTML("beforeend", '<div class="toast toast-error">Server nicht erreichbar</div>');
  });
  document.addEventListener("htmx:responseError", () => {
    const box = $("#toasts");
    if (box) box.insertAdjacentHTML("beforeend", '<div class="toast toast-error">Aktion fehlgeschlagen</div>');
  });
})();
