// The Signal drawing: thin lines with one accent. Log in shows the
// runs converging on the right; sign-up, setup and invites show one agent
// fanning out from the left. Drawn in a 1440 x 900 frame scaled to cover.

export const SIGNAL_W = 1440;
export const SIGNAL_H = 900;
export const STILL_T = 6500;

function mulberry32(seed) {
  let a = seed;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const LINES = {};
const linesFor = (login) => {
  const key = login ? "login" : "signup";
  if (!LINES[key]) {
    const rnd = mulberry32(login ? 7 : 11);
    LINES[key] = Array.from({ length: 220 }, () => ({
      a: 0.05 + rnd() * 0.07,
      y0: rnd() * 1000 - 50,
      amp: 10 + rnd() * 40,
      f: 0.004 + rnd() * 0.008,
      ph: rnd() * 6.28,
      sp: 0.00015 + rnd() * 0.0003,
      dr: rnd() * 6.28,
    }));
  }
  return LINES[key];
};

// ctx must already carry the cover transform; draws in the 1440 x 900 frame.
// `accent` is the resolved --ds-accent-solid token (see use-signal-canvas.js).
export function drawSignal(ctx, mode, t, accent) {
  const W = SIGNAL_W;
  const H = SIGNAL_H;
  const login = mode === "login";
  ctx.clearRect(-W, -H, W * 3, H * 3);
  const fx = login ? 1180 : 360;
  const fy = 470;
  const yAt = (x, y0, amp, f, ph) => {
    const u = login
      ? Math.min(x / fx, 1)
      : Math.max(0, Math.min((W - x) / (W - fx), 1));
    const e = u * u * (3 - 2 * u);
    return y0 + (fy - y0) * e + amp * (1 - e) * Math.sin(x * f + ph);
  };
  const path = (y0, amp, f, ph) => {
    ctx.beginPath();
    for (let x = 0; x <= W; x += 8) {
      const y = yAt(x, y0, amp, f, ph);
      if (x) ctx.lineTo(x, y);
      else ctx.moveTo(x, y);
    }
    ctx.stroke();
  };
  // A quiet singularity: lines brighten a little as they near the point.
  const near = ctx.createRadialGradient(fx, fy, 0, fx, fy, 900);
  near.addColorStop(0, "rgba(239, 239, 241, 1)");
  near.addColorStop(0.25, "rgba(239, 239, 241, 0.85)");
  near.addColorStop(1, "rgba(239, 239, 241, 0.72)");
  ctx.strokeStyle = near;
  ctx.lineWidth = 1;
  linesFor(login).forEach((l) => {
    ctx.globalAlpha = l.a * (0.75 + 0.25 * Math.sin(t * 0.0006 + l.dr));
    path(l.y0 + 10 * Math.sin(t * 0.00025 + l.dr), l.amp, l.f, l.ph + t * l.sp);
  });
  const ay0 = login ? 180 : 760;
  const aph = 1.2 + t * 0.0003;
  ctx.globalAlpha = 1;
  ctx.strokeStyle = accent;
  ctx.lineWidth = 1.5;
  path(ay0, 24, 0.006, aph);
  const tx = runX(mode, t);
  const dir = login ? 1 : -1;
  for (let k = 8; k >= 0; k -= 1) {
    const x = tx - dir * k * 7;
    if (x >= 0 && x <= W) {
      ctx.globalAlpha = (1 - k / 9) * 0.9;
      ctx.fillStyle = accent;
      ctx.beginPath();
      ctx.arc(x, yAt(x, ay0, 24, 0.006, aph), k ? 1.6 : 3, 0, 6.283);
      ctx.fill();
    }
  }
  const passed = dir === 1 ? tx - fx : fx - tx;
  const pulse = passed > 0 && passed < 220 ? passed / 220 : -1;
  ctx.globalAlpha = 1;
  ctx.fillStyle = accent;
  ctx.beginPath();
  ctx.arc(fx, fy, 4, 0, 6.28);
  ctx.fill();
  if (pulse >= 0) {
    ctx.globalAlpha = 0.6 * (1 - pulse);
    ctx.strokeStyle = accent;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.arc(fx, fy, 4 + pulse * 22, 0, 6.283);
    ctx.stroke();
  }
  ctx.globalAlpha = 1;
}

// Where the moving run is along the accent line.
export function runX(mode, t) {
  const u = (t % 9000) / 9000;
  return mode === "login"
    ? u * (SIGNAL_W + 120) - 60
    : SIGNAL_W + 60 - u * (SIGNAL_W + 120);
}
