/* Assay motion: enter stagger, count-up, failure drawer. Vanilla, no deps.
   Every duration/easing is read from design/tokens.css custom properties.
   Load it in <head> (it marks <html class="js"> before first paint). See DESIGN.md. */
(function () {
  "use strict";
  var root = document.documentElement;
  root.classList.add("js");
  var reduce = window.matchMedia("(prefers-reduced-motion: reduce)");

  function token(name) { return getComputedStyle(root).getPropertyValue(name).trim(); }
  function easing() { return token("--ease-out") || "ease-out"; }   // "" would make animate() throw
  // Web Animations are progressive: a browser without them just shows the final state.
  function animate(el, frames, opts) { if (el && typeof el.animate === "function") el.animate(frames, opts); }
  function ms(name) { var v = token(name); return v.endsWith("ms") ? parseFloat(v) : parseFloat(v) * 1000 || 0; }
  function px(name) { return parseFloat(token(name)) || 0; }

  // Enter: fade + rise, staggered per section ([data-enter]) and per row inside
  // a [data-enter-rows] container. transform/opacity only; ease-out so nothing waits.
  function enter() {
    var ease = easing(), dur = ms("--dur-enter"), rise = px("--rise");
    var sectionGap = ms("--stagger-section"), rowGap = ms("--stagger-row");
    var sections = document.querySelectorAll("[data-enter]");
    sections.forEach(function (el, i) {
      var delay = Math.min(i, 10) * sectionGap;
      animate(el,
        [{ opacity: 0, transform: "translateY(" + rise + "px)" }, { opacity: 1, transform: "none" }],
        { duration: dur, delay: delay, easing: ease, fill: "both" }
      );
      el.querySelectorAll("[data-enter-rows] > *").forEach(function (row, j) {
        animate(row,
          [{ opacity: 0, transform: "translateY(" + rise / 2 + "px)" }, { opacity: 1, transform: "none" }],
          { duration: dur, delay: delay + Math.min(j, 14) * rowGap, easing: ease, fill: "both" }
        );
      });
    });
  }

  // Count-up: <span data-count="73.3" data-decimals="1">73.3</span>. The final
  // value is already in the markup, so no-JS and reduced-motion show it as is.
  function countUp() {
    if (reduce.matches) return;
    var dur = ms("--dur-count");
    document.querySelectorAll("[data-count]").forEach(function (el) {
      var to = parseFloat(el.getAttribute("data-count"));
      var dp = parseInt(el.getAttribute("data-decimals") || "0", 10);
      if (!isFinite(to)) return;
      var start = performance.now();
      function frame(now) {
        var t = Math.min(1, (now - start) / dur);
        var eased = 1 - Math.pow(1 - t, 4);            // easeOutQuart
        el.textContent = (to * eased).toFixed(dp);
        if (t < 1) requestAnimationFrame(frame);
      }
      el.textContent = (0).toFixed(dp);
      requestAnimationFrame(frame);
    });
  }

  // Drawer. Markup (DESIGN.md "drawer"): a [data-drawer-host] holding cells
  // ([data-cell="<id>"]), one <template id="panel-<id>"> per cell, and an
  // <aside data-drawer> with [data-drawer-body] and a [data-drawer-close] button.
  function drawers() {
    document.querySelectorAll("[data-drawer-host]").forEach(function (host) {
      var drawer = host.querySelector("[data-drawer]");
      var body = host.querySelector("[data-drawer-body]");
      if (!drawer || !body) return;
      var current = null, opener = null, pointer = false, seq = 0;

      // Clone the cell's panel in; its blocks (heading, verdicts, checks, trace,
      // replay) rise in one after another, so the eye lands on the verdict first.
      function fill(id) {
        var tpl = id ? document.getElementById("panel-" + id) : null;
        body.replaceChildren(tpl && tpl.content ? tpl.content.cloneNode(true) : document.createTextNode(""));
        var ease = easing(), dur = ms("--dur-drawer"), rise = px("--rise-swap"), gap = ms("--stagger-row");
        Array.prototype.forEach.call(body.children, function (el, i) {
          animate(el,
            [{ opacity: 0, transform: "translateY(" + rise + "px)" }, { opacity: 1, transform: "none" }],
            { duration: dur, delay: Math.min(i, 4) * gap, easing: ease, fill: "both" }
          );
        });
      }
      function select(btn) {
        host.querySelectorAll("[data-cell]").forEach(function (b) {
          b.setAttribute("aria-pressed", b === btn ? "true" : "false");
        });
      }
      function open(btn, viaPointer) {
        var id = btn.getAttribute("data-cell");
        if (!id) return;
        if (id === current) return close();
        opener = btn;
        pointer = viaPointer;
        select(btn);
        var mine = ++seq;
        if (current === null) {                       // closed -> open
          fill(id);
          drawer.hidden = false;
          drawer.removeAttribute("inert");
          void drawer.offsetWidth;                     // commit the closed state so it transitions
          host.classList.add("is-open");
        } else {                                       // open -> cross-fade the content
          body.classList.add("is-swapping");          // out: fade + rise
          setTimeout(function () {
            if (mine !== seq) return;                  // a later click won
            fill(id);                                  // in: the blocks stagger up
            body.style.transition = "none";            // so the body itself snaps back
            body.classList.remove("is-swapping");
            void body.offsetWidth;
            body.style.transition = "";
          }, ms("--dur-swap"));
        }
        current = id;
      }
      // Keyboard users get focus back on the cell they opened. A pointer user gets the
      // page back exactly as it was before the click: no focus ring left on the cell.
      function close() {
        if (current === null) return;
        host.classList.remove("is-open");
        select(null);
        current = null;
        drawer.setAttribute("inert", "");
        setTimeout(function () { if (current === null) drawer.hidden = true; }, ms("--dur-drawer-out"));
        var active = document.activeElement;
        if (pointer) {
          if (active && (active === opener || drawer.contains(active))) active.blur();
        } else if (opener && typeof opener.focus === "function") {
          opener.focus({ preventScroll: true });
        }
      }

      host.addEventListener("click", function (e) {
        var target = e.target instanceof Element ? e.target : null;
        if (!target) return;
        var btn = target.closest("[data-cell]");
        if (btn && host.contains(btn)) return open(btn, e.detail > 0);   // detail 0 = Enter/Space
        if (target.closest("[data-drawer-close]")) close();
      });
      // Esc closes from anywhere on the page, not only while focus is inside the host.
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && current !== null) close();
      });
    });
  }

  function init() { enter(); countUp(); drawers(); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
