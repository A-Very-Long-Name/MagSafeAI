(() => {
  "use strict";
  const demo = document.querySelector("#demo");
  const modes = Array.from(demo.querySelectorAll(".options a"));
  const animated = demo.querySelector(".visual img");
  const still = demo.querySelector("canvas");
  const toggle = demo.querySelector(".toggle");
  const caption = demo.querySelector(".caption");
  const download = demo.querySelector(".download");
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let stopped = motion.matches;
  let active = modes[0];

  function renderStill() {
    if (stopped && animated.complete && animated.naturalWidth) {
      // Canvas uses the first frame of an animated image. Never draw a new pulse.
      still.getContext("2d").drawImage(animated, 0, 0);
    }
  }
  function motionState() {
    demo.dataset.still = String(stopped);
    toggle.textContent = stopped ? toggle.dataset.play : toggle.dataset.stop;
    animated.hidden = stopped;
    still.hidden = !stopped;
    if (!stopped) animated.dataset.allow = "";
    renderStill();
  }
  function select(next) {
    active = next;
    for (const link of modes) {
      link.classList.toggle("chosen", link === active);
      link.setAttribute("aria-pressed", String(link === active));
    }
    const label = document.createElement("b");
    label.textContent = active.dataset.title;
    caption.replaceChildren(label, document.createTextNode(" " + active.dataset.caption));
    animated.alt = active.dataset.alt;
    still.setAttribute("aria-label", active.dataset.alt);
    animated.src = active.href;
    download.href = active.href;
    download.setAttribute("aria-label", active.textContent.trim() + " GIF");
    motionState();
  }
  function plain(event) {
    return !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0;
  }
  animated.addEventListener("load", renderStill);
  for (const [index, link] of modes.entries()) {
    link.setAttribute("role", "button");
    link.addEventListener("click", (event) => {
      if (!plain(event)) return;
      event.preventDefault();
      select(link);
    });
    link.addEventListener("keydown", (event) => {
      const target = {
        ArrowRight: (index + 1) % modes.length,
        ArrowLeft: (index + modes.length - 1) % modes.length,
        Home: 0,
        End: modes.length - 1,
        " ": index,
      }[event.key];
      if (target === undefined) return;
      event.preventDefault();
      modes[target].focus();
      select(modes[target]);
    });
  }
  for (const link of document.querySelectorAll("a.preview")) {
    link.addEventListener("click", (event) => {
      if (!plain(event)) return;
      const item = modes.find((mode) => mode.href === link.href);
      if (!item) return;
      event.preventDefault();
      select(item);
      demo.scrollIntoView({ block: "center" });
      item.focus({ preventScroll: true });
    });
  }
  toggle.addEventListener("click", () => {
    stopped = !stopped;
    motionState();
  });
  motion.addEventListener("change", (e) => {
    stopped = e.matches;
    motionState();
  });
  select(active);
  toggle.hidden = false;
  for (const button of document.querySelectorAll(".copy")) {
    const caption = button.querySelector("span");
    const initial = caption.textContent;
    const block = button.parentElement.querySelector("code");
    let reset;
    if (!navigator.clipboard?.writeText) continue;
    button.hidden = false;
    button.addEventListener("click", async () => {
      clearTimeout(reset);
      try {
        await navigator.clipboard.writeText(block.textContent);
        caption.textContent = button.dataset.done;
      } catch {
        const range = document.createRange();
        range.selectNodeContents(block);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        caption.textContent = button.dataset.manual;
      }
      reset = setTimeout(() => {
        caption.textContent = initial;
      }, 2400);
    });
  }
  const lang = document.querySelector(".language");
  function localizedLink() {
    const to = new URL(lang.href);
    to.hash = document.getElementById(location.hash.slice(1)) ? location.hash : "";
    lang.href = to.href;
  }
  localizedLink();
  window.addEventListener("hashchange", localizedLink);
})();
