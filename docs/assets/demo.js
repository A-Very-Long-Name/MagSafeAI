(() => {
  "use strict";
  const demo = document.querySelector("#demo");
  const modes = Array.from(demo.querySelectorAll(".options a"));
  const stage = demo.querySelector(".visual");
  const first = stage.querySelector("img");
  const still = demo.querySelector("canvas");
  const toggle = demo.querySelector(".toggle");
  const caption = demo.querySelector(".caption");
  const download = demo.querySelector(".download");
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let stopped = motion.matches;
  let active = modes[0];
  const pictures = new Map();
  const fallback = document.createElement("div");
  fallback.className = "signal-poster";
  fallback.setAttribute("role", "img");
  const stamp = document.createElement("span");
  const line = document.createElement("i");
  fallback.append(stamp, line);
  stage.append(fallback);
  const zh = document.documentElement.lang.startsWith("zh");

  // A separate image per signal prevents a slow response from painting an
  // earlier signal beneath the next label. Only mount the selected image.
  function picture(link) {
    if (pictures.has(link)) return pictures.get(link);
    const img = link === modes[0] ? first : new Image(560, 346);
    pictures.set(link, img);
    img.alt = link.dataset.alt;
    img.hidden = true;
    const refresh = () => {
      if (active === link) motionState();
    };
    img.addEventListener("load", refresh);
    img.addEventListener("error", refresh);
    if (img !== first) {
      img.fetchPriority = active === link ? "high" : "low";
      img.src = link.href;
    }
    return img;
  }
  function motionState() {
    demo.dataset.still = String(stopped);
    toggle.textContent = stopped ? toggle.dataset.play : toggle.dataset.stop;
    const img = picture(active);
    img.fetchPriority = "high";
    const ready = img.complete && img.naturalWidth > 0;
    stage.setAttribute("aria-busy", String(!img.complete));
    img.hidden = !ready || stopped;
    still.hidden = !ready || !stopped;
    fallback.hidden = ready;
    if (!ready) {
      fallback.dataset.signal = active.href.split("/").pop().split(".")[0];
      fallback.setAttribute("aria-label", active.dataset.alt);
      stamp.textContent = img.complete
        ? zh
          ? "动图暂不可用"
          : "GIF unavailable"
        : zh
          ? "正在加载动图"
          : "Loading GIF";
    } else if (stopped) {
      still.setAttribute("aria-label", active.dataset.alt);
      // Canvas draws the first frame instead of playing the animation.
      still.getContext("2d").drawImage(img, 0, 0);
    } else {
      img.dataset.allow = "";
    }
    if (!stopped && !navigator.connection?.saveData && first.complete) {
      for (const link of modes) picture(link);
    }
  }
  function select(next) {
    const previous = pictures.get(active);
    active = next;
    const current = picture(active);
    if (previous && previous !== current) previous.replaceWith(current);
    for (const link of modes) {
      link.classList.toggle("chosen", link === active);
      link.setAttribute("aria-pressed", String(link === active));
    }
    const label = document.createElement("b");
    label.textContent = active.dataset.title;
    caption.replaceChildren(label, document.createTextNode(" " + active.dataset.caption));
    download.href = active.href;
    download.setAttribute("aria-label", active.textContent.trim() + " GIF");
    motionState();
  }
  function plain(event) {
    return !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0;
  }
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
