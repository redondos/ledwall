/**
 * warm-particles-s3 — a drifting swarm for the square 16x16 model.
 *
 * The JS port of bridge.py's `_make_particles`, so the live Chromatik look and
 * the flash GIF playlist share one aesthetic. Same construction: every
 * particle's travel, wobble and pulse completes a whole number of cycles per
 * PERIOD, so the animation loops seamlessly and can be baked to a GIF with no
 * crossfade. Positions wrap on the panel torus, and each glow is stretched
 * along its own direction of travel, which is what reads as motion.
 *
 * The ScriptPattern environment gives us `point.index`, `point.xn/yn` and a
 * per-frame `deltaMs` — but no model handle and no per-frame hook. So frames
 * are detected by the point index restarting, and all particle state is
 * advanced once there rather than 256 times.
 */

knob("count",  "Count",  "How many particles are alive", 0.30);
knob("rate",   "Rate",   "Drift speed multiplier", 0.4);
knob("size",   "Size",   "Glow radius", 0.40);
knob("warmth", "Warmth", "Hue: deep amber to pale gold", 0.42);
knob("level",  "Level",  "Overall brightness", 1.0);
toggle("pulse", "Pulse", "Let each particle breathe", true);

var W = 16.0, H = 16.0;          // free-tier model; bridge upscales 4x to 64x64
var PERIOD = 6.0;                // seconds; matches the GIF playlist's loop
var MAX = 20;                    // same particle density as the M4's 32x16 model
var TWO_PI = 2.0 * Math.PI;

// Deterministic PRNG so the swarm is identical on every reload — Math.random()
// would reshuffle the look each time. xorshift32, bitwise only: the JS engine
// here is Nashorn (ES5.1), which has no Math.imul.
function rng(seed) {
  var s = seed | 0;
  if (s === 0) { s = 1; }
  return function () {
    s ^= s << 13; s |= 0;
    s ^= s >>> 17;
    s ^= s << 5;  s |= 0;
    return (s >>> 0) / 4294967296;
  };
}

var p = { x0: [], y0: [], vx: [], vy: [], ux: [], uy: [], nx: [], ny: [],
          wk: [], wp: [], pk: [], pp: [], wt: [], sig: [], str: [] };

(function build() {
  var r = rng(7);
  for (var i = 0; i < MAX; i++) {
    p.x0[i] = r() * W;
    p.y0[i] = r() * H;
    // Integer panel crossings per PERIOD keep the wrap seamless.
    var kx = [-2, -1, 1, 2][Math.floor(r() * 4)];
    var ky = [-1, 0, 0, 1][Math.floor(r() * 4)];
    p.vx[i] = kx * W / PERIOD;
    p.vy[i] = ky * H / PERIOD;
    var sp = Math.sqrt(p.vx[i] * p.vx[i] + p.vy[i] * p.vy[i]);
    p.ux[i] = p.vx[i] / sp;  p.uy[i] = p.vy[i] / sp;   // along travel
    p.nx[i] = -p.uy[i];      p.ny[i] = p.ux[i];        // across travel
    p.wk[i] = 1 + Math.floor(r() * 2);                 // wobble cycles/loop
    p.wp[i] = r() * TWO_PI;
    p.pk[i] = 1 + Math.floor(r() * 3);                 // pulse cycles/loop
    p.pp[i] = r() * TWO_PI;
    p.wt[i] = 0.55 + r() * 0.45;                       // per-particle weight
    p.sig[i] = 0.55 + r() * 0.55;                      // glow radius, px
    p.str[i] = 2.0 + r() * 1.6;                        // stretch along travel
  }
})();

var WOBBLE = 2.6;                 // peak perpendicular excursion, px

// Per-frame scratch, recomputed once per frame in the index-0 branch.
var cx = [], cy = [], amp = [], ia = [], ic = [], sx = [], sy = [], tx = [], ty = [];
var live = 0, gain = 1.0, t = 0.0, lastIndex = 1e9, primed = false;

function step(deltaMs) {
  t += deltaMs / 1000.0;
  if (t > PERIOD) { t -= PERIOD; }               // stay in one loop period
  live = Math.max(1, Math.round(count * MAX));
  var phase = TWO_PI * t / PERIOD;
  var sigScale = 0.55 + 1.7 * size;
  gain = level * 255.0;
  for (var i = 0; i < live; i++) {
    var w = Math.sin(p.wk[i] * phase + p.wp[i]);
    var tt = t * (0.25 + 2.25 * rate);
    var x = p.x0[i] + p.vx[i] * tt + WOBBLE * w * p.nx[i];
    var y = p.y0[i] + p.vy[i] * tt + WOBBLE * w * p.ny[i];
    cx[i] = ((x % W) + W) % W;
    cy[i] = ((y % H) + H) % H;
    var sg = p.sig[i] * sigScale;
    ia[i] = 1.0 / (2.0 * sg * sg);                         // across travel
    ic[i] = ia[i] / (p.str[i] * p.str[i]);                 // along travel
    var pulseAmt = pulse ? (0.65 + 0.35 * Math.sin(p.pk[i] * phase + p.pp[i])) : 1.0;
    amp[i] = p.wt[i] * pulseAmt;
    sx[i] = p.ux[i]; sy[i] = p.uy[i];
    tx[i] = p.nx[i]; ty[i] = p.ny[i];
  }
}

function renderPoint(point, deltaMs) {
  if (point.index <= lastIndex) {                 // point order restarted: new frame
    step(primed ? deltaMs : 0);
    primed = true;
  }
  lastIndex = point.index;

  var px = point.xn * W, py = point.yn * H;
  var soft = 0.0;
  for (var i = 0; i < live; i++) {
    // Signed toroidal deltas so a glow crossing an edge stays whole.
    var dx = px - cx[i]; dx -= W * Math.round(dx / W);
    var dy = py - cy[i]; dy -= H * Math.round(dy / H);
    var along = dx * sx[i] + dy * sy[i];
    var across = dx * tx[i] + dy * ty[i];
    var e = along * along * ic[i] + across * across * ia[i];
    if (e < 4.0) { soft += amp[i] * Math.exp(-e); }   // beyond ~2 sigma it cannot read
  }
  // Pedestal: the gaussian tails never truly reach zero, and on a 4-bit panel a
  // 2% tail still lights a pixel. Subtracting a floor keeps the black black,
  // which is the whole point of this look.
  soft = (soft - 0.14) / 0.86;
  if (soft <= 0.0) { return hsb(0, 0, 0); }

  // Warm halo that whitens into a hot core, like the bridge's two-tone glow.
  var hot = soft > 0.55 ? Math.min(1.0, (soft - 0.55) / 0.45) : 0.0;
  var hue = 18 + 34 * warmth + 12 * hot;
  var sat = 100 - 72 * hot;
  var bri = Math.min(100.0, (soft * 0.78 + hot * 0.52) * gain / 2.55);
  return hsb(hue, sat, bri);
}
