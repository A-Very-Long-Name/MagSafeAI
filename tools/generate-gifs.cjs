const fs = require("fs"),
  path = require("path"),
  { Resvg } = require("@resvg/resvg-js"),
  { GIFEncoder } = require("gifenc");
const dir = path.resolve(__dirname, "../docs/assets");
const raw = fs.readFileSync(path.join(dir, "connector.svg"), "utf8");
const cfg = JSON.parse(
  fs.readFileSync(path.join(dir, "../../config.json")),
).timing;
const W = 560,
  photoH = Math.round((W * 392) / 700),
  H = photoH + 32,
  scale = W / 700;
const render = new Resvg(raw, { fitTo: { mode: "width", value: W } }).render();
const pixels = render.pixels;
if (render.height !== photoH) throw "dimension";
const wheel = {
  amber: {
    core: [255, 185, 33],
    rim: [255, 150, 5],
    spread: [255, 137, 4],
    bar: [193, 79, 4],
  },
  green: {
    core: [150, 250, 62],
    rim: [127, 241, 45],
    spread: [136, 249, 52],
    bar: [28, 133, 53],
  },
};
const {
  fast_on_ms: on,
  fast_off_ms: off,
  green_on_ms: rise,
  green_off_ms: dip,
  failure_on_ms: lit,
  failure_gap_ms: gap,
  failure_pause_ms: pause,
} = cfg;
const modes = {
  running: ["amber", [cfg.slow_on_ms, cfg.slow_off_ms], 2],
  waiting: ["amber", [on, off], 10],
  completed: ["green", [rise, dip], 3, "breathe"],
  failed: [
    "amber",
    Array.from({ length: cfg.failure_count }, (_, i) => [
      lit,
      i === cfg.failure_count - 1 ? pause : gap,
    ]).flat(),
    3,
  ],
  idle: ["green", [4000], 1],
  off: ["amber", [4000], 1, "off"],
  orange: ["amber", [4000], 1],
  "green-slow": ["green", [cfg.slow_on_ms, cfg.slow_off_ms], 2],
  "burst-envelope": ["amber", [cfg.failure_burst_ms, pause], 3],
};
function mix(a, b, x) {
  return a.map((v, i) =>
    Math.max(0, Math.min(255, Math.round(v + (b[i] - v) * x))),
  );
}
const base = [...Array(86)].map((_, i) => [i * 3, i * 3, i * 3]);
const same = [...Array(15)].map((_, i) => [
  i * 2 + 226,
  i * 2 + 226,
  i * 2 + 224,
]);
const metal = [...Array(30)].map((_, i) => [
  i * 2 + 170,
  i * 2 + 171,
  i * 2 + 174,
]);
function frameBase(color) {
  const c = wheel[color];
  const pal = [
    [0, 0, 0],
    ...base,
    ...same,
    ...metal,
    c.bar,
    [25, 25, 27],
    [37, 38, 41],
    [44, 44, 48],
    [65, 65, 69],
    [208, 207, 208],
    [250, 250, 248],
  ];
  for (let level = 0; level <= 12; level++)
    pal.push(mix(c.rim, c.core, level / 12));
  for (let shade of [199, 206, 212, 216, 220, 225])
    for (let level of [
      0, 0.015, 0.03, 0.045, 0.06, 0.085, 0.11, 0.145, 0.18, 0.22, 0.27, 0.33,
      0.42, 0.51, 0.65,
    ])
      pal.push(mix([shade, shade + 1, shade + 3], c.spread, level));
  for (let level = 0; level < 12; level++)
    pal.push(mix([211, 212, 215], c.core, level / 12));
  if (pal.length > 256) throw "palette " + pal.length;
  const lut = new Map();
  function index(r, g, b) {
    const k = (r << 16) | (g << 8) | b;
    if (lut.has(k)) return lut.get(k);
    let best = Infinity,
      n;
    for (let j = 1; j < pal.length; j++) {
      const col = pal[j],
        d = (col[0] - r) ** 2 + (col[1] - g) ** 2 + (col[2] - b) ** 2;
      if (d < best) {
        best = d;
        n = j;
      }
    }
    lut.set(k, n);
    return n;
  }
  const img = new Uint8Array(W * H);
  for (let i = 0; i < photoH * W; i++)
    img[i] = index(pixels[i * 4], pixels[i * 4 + 1], pixels[i * 4 + 2]);
  img.fill(index(250, 250, 248), photoH * W);
  return { pal, index, img };
}
const bg = { amber: frameBase("amber"), green: frameBase("green") };
const gradient = (x) =>
  0.5 - 0.5 * Math.cos(Math.max(0, Math.min(x, 1)) * Math.PI);
function glow(mode, color, intensity, index, base) {
  const next = base.slice(),
    c = wheel[color];
  for (let dy = -50; dy <= 50; dy++) {
    for (let dx = -50; dx <= 50; dx++) {
      const x = Math.round(340 * scale) + dx,
        y = Math.round(192 * scale) + dy;
      const r = Math.hypot((x + 0.5) / scale - 340, (y + 0.5) / scale - 192);
      if (r > 60) continue;
      const at = y * W + x;
      const under = [pixels[at * 4], pixels[at * 4 + 1], pixels[at * 4 + 2]];
      const spread = 0.45 * Math.exp(-Math.max(0, r - 6) / 5.5);
      const core = mix(c.rim, c.core, 1 - Math.min(1, (r / 8) ** 2.8));
      let col = mix(under, c.spread, spread * intensity);
      col = mix(col, core, Math.max(0, Math.min(1, 8.6 - r)) * intensity);
      next[at] = index(...col);
    }
  }
  return next;
}
function make(name, definition) {
  const [color, steps, cycles, curve] = definition,
    c = wheel[color];
  const period = steps.reduce((a, b) => a + b),
    length = period * cycles;
  const { pal, index, img } = bg[color];
  function brightness(ms) {
    const t = ms % period;
    if (curve === "off") return 0;
    if (curve === "breathe")
      return (
        0.035 +
        0.965 * gradient(t < rise ? Math.min(1, t / 410) : 1 - (t - rise) / dip)
      );
    let at = 0;
    for (let j = 0; j < steps.length; j++)
      if (t < (at += steps[j])) return j % 2 === 0 ? 1 : 0;
    return 0;
  }
  const gif = GIFEncoder(),
    cache = new Map();
  let last = null,
    frames = 0;
  for (let start = 0; start < length; start += period) {
    const intervals = [];
    for (const step of steps) {
      const points = Math.max(
        1,
        Math.round(step / (curve === "breathe" ? 35 : 80)),
      );
      for (let k = 0; k < points; k++)
        intervals.push(
          10 *
            (Math.round(((k + 1) * step) / (10 * points)) -
              Math.round((k * step) / (10 * points))),
        );
    }
    let t = start;
    for (const dt of intervals) {
      const intensity =
        curve === "breathe"
          ? Math.round(brightness(t + dt / 2 + 480) * 40) / 40
          : brightness(t);
      if (!cache.has(intensity))
        cache.set(intensity, glow(name, color, intensity, index, img));
      const frame = cache.get(intensity).slice();
      // A neutral four-second ruler (or three full cycles) is distinct from the lamp.
      const from = 22,
        to = W - 22,
        py = H - 16,
        bright = index(...c.bar),
        neutral = index(155, 155, 153),
        black = index(39, 40, 39),
        white = index(250, 250, 250);
      const n = from + Math.round((t / length) * (to - from));
      for (let x = from; x <= to; x++) {
        const light = brightness(
          Math.min(
            length - 1,
            Math.floor(((x - from) * length) / (to - from)),
          ) + (curve === "breathe" ? 480 : 0),
        );
        const radius = Math.round(1.9 * light);
        for (let dy = -radius; dy <= radius; dy++)
          frame[(py + dy) * W + x] = light > 0.5 ? bright : neutral;
      }
      for (let dy = -8; dy <= 8; dy++)
        for (let dx = -2; dx <= 2; dx++)
          frame[(py + dy) * W + n + dx] =
            Math.abs(dx) === 2 || Math.abs(dy) === 8 ? white : black;
      const diff = frame.slice();
      if (last)
        for (let i = 0; i < diff.length; i++)
          if (frame[i] === last[i]) diff[i] = 0;
      gif.writeFrame(diff, W, H, {
        palette: last ? undefined : pal,
        delay: dt,
        repeat: 0,
        transparent: !!last,
        transparentIndex: 0,
        dispose: 1,
      });
      last = frame;
      t += dt;
      frames++;
    }
    if (t !== start + period) throw "timing";
  }
  gif.finish();
  const out = gif.bytes();
  fs.writeFileSync(path.join(dir, name + ".gif"), out);
  console.log(name, period, cycles, length, frames, out.length);
}
for (const [name, def] of Object.entries(modes)) make(name, def);
