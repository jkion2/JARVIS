// JARVIS's presence: a sphere of glowing points with a bright core and HUD rings, drawn on a
// canvas. It breathes when idle, ripples with the voice it hears, spins up while thinking,
// and pulses with the loudness of its own speech (levels come from Web Audio analysers).
class Orb {
  constructor(canvas, level = () => 0) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.level = level; // () => 0..1, current loudness
    this.state = "idle";
    this.smooth = 0;
    this.spin = 0;
    this.flashUntil = 0;
    this.points = Orb.sphere(1400);
    this.ringAngles = [0, 0, 0];
    this.last = performance.now();
    new ResizeObserver(() => this.resize()).observe(canvas);
    this.resize();
    requestAnimationFrame((t) => this.frame(t));
  }

  // Evenly spread points on a sphere (Fibonacci lattice).
  static sphere(n) {
    const pts = [];
    const golden = Math.PI * (3 - Math.sqrt(5));
    for (let i = 0; i < n; i++) {
      const y = 1 - (i / (n - 1)) * 2;
      const r = Math.sqrt(1 - y * y);
      const a = golden * i;
      pts.push([Math.cos(a) * r, y, Math.sin(a) * r, Math.random() * Math.PI * 2]);
    }
    return pts;
  }

  setState(state) { this.state = state; }
  flash(seconds = 1.2) { this.flashUntil = performance.now() + seconds * 1000; } // typed replies

  resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const { width, height } = this.canvas.getBoundingClientRect();
    this.canvas.width = Math.max(1, width * dpr);
    this.canvas.height = Math.max(1, height * dpr);
    this.dpr = dpr;
  }

  palette() {
    switch (this.state) {
      case "offline": return { hue: 205, sat: 15, light: 45, glow: 0.25 };
      case "muted": return { hue: 355, sat: 70, light: 62, glow: 0.35 };
      case "thinking": return { hue: 192, sat: 95, light: 66, glow: 0.8 };
      case "hearing": return { hue: 185, sat: 100, light: 75, glow: 0.95 };
      case "speaking": return { hue: 198, sat: 100, light: 68, glow: 1 };
      case "engaged": return { hue: 196, sat: 100, light: 64, glow: 0.8 };
      default: return { hue: 200, sat: 90, light: 60, glow: 0.6 };
    }
  }

  frame(now) {
    const dt = Math.min(0.05, (now - this.last) / 1000);
    this.last = now;
    const t = now / 1000;
    const { ctx, canvas } = this;
    const w = canvas.width, h = canvas.height;
    // Sit a little high, leaving room for the captions underneath.
    const cx = w / 2, cy = h * 0.42;
    const R = Math.min(w * 0.5, h * 0.72) * 0.36;

    // Loudness drives everything; a breathing baseline keeps it alive when quiet.
    let target = this.level();
    if (now < this.flashUntil) target = Math.max(target, 0.35 + 0.25 * Math.sin(t * 14));
    const breathe = 0.06 + 0.04 * Math.sin(t * 1.3);
    if (this.state === "offline") target = 0;
    this.smooth += (Math.max(target, 0) - this.smooth) * (target > this.smooth ? 0.35 : 0.08);
    const lvl = Math.min(1, this.smooth + breathe);

    const speed = { thinking: 1.6, hearing: 0.6, speaking: 0.5, offline: 0.05 }[this.state] ?? 0.18;
    this.spin += dt * speed;
    const p = this.palette();
    const color = (a, dl = 0) => `hsla(${p.hue}, ${p.sat}%, ${p.light + dl}%, ${a})`;

    ctx.clearRect(0, 0, w, h);
    ctx.globalCompositeOperation = "lighter";

    // Halo.
    const halo = ctx.createRadialGradient(cx, cy, R * 0.2, cx, cy, R * 2.4);
    halo.addColorStop(0, color(0.3 * p.glow + lvl * 0.3));
    halo.addColorStop(0.45, color(0.06 * p.glow + lvl * 0.06));
    halo.addColorStop(1, color(0));
    ctx.fillStyle = halo;
    ctx.fillRect(0, 0, w, h);

    // The sphere of points: rotating, tilted, rippling with the voice.
    const tilt = 0.42, ct = Math.cos(tilt), st = Math.sin(tilt);
    const cs = Math.cos(this.spin), sn = Math.sin(this.spin);
    const ripple = lvl * 0.16;
    for (const [x0, y0, z0, phase] of this.points) {
      const x1 = x0 * cs - z0 * sn, z1 = x0 * sn + z0 * cs;
      const y2 = y0 * ct - z1 * st, z2 = y0 * st + z1 * ct;
      const r = R * (1 + ripple * Math.sin(t * 7 + phase * 3 + y0 * 4));
      const persp = 1.6 / (2.6 - z2);
      const px = cx + x1 * r * persp, py = cy + y2 * r * persp;
      const depth = (z2 + 1) / 2; // 0 back .. 1 front
      const size = (0.6 + depth * 1.5) * this.dpr * (1 + lvl * 0.6);
      ctx.fillStyle = color(0.2 + depth * 0.8 * (0.6 + p.glow * 0.4), depth * 16);
      ctx.fillRect(px - size / 2, py - size / 2, size, size);
    }

    // Core.
    const coreR = R * (0.32 + lvl * 0.45);
    const core = ctx.createRadialGradient(cx, cy, 0, cx, cy, coreR);
    core.addColorStop(0, `hsla(${p.hue}, 100%, 97%, ${0.7 + lvl * 0.3})`);
    core.addColorStop(0.35, color(0.35 + lvl * 0.4, 8));
    core.addColorStop(1, color(0));
    ctx.fillStyle = core;
    ctx.beginPath();
    ctx.arc(cx, cy, coreR, 0, Math.PI * 2);
    ctx.fill();

    // HUD rings: broken arcs turning at different speeds.
    const rings = [
      { r: 1.32, width: 1.2, dash: [R * 0.5, R * 0.12], v: 0.25 },
      { r: 1.48, width: 2.2, dash: [R * 0.08, R * 0.05], v: -0.12 },
      { r: 1.66, width: 1, dash: [R * 1.4, R * 0.35, R * 0.1, R * 0.35], v: 0.06 },
    ];
    ctx.lineCap = "round";
    rings.forEach((ring, i) => {
      this.ringAngles[i] += dt * ring.v * (1 + speed * 2);
      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(this.ringAngles[i]);
      ctx.setLineDash(ring.dash);
      ctx.lineWidth = ring.width * this.dpr;
      ctx.strokeStyle = color(0.22 + p.glow * 0.25 + lvl * 0.35);
      ctx.beginPath();
      ctx.arc(0, 0, R * ring.r * (1 + lvl * 0.04), 0, Math.PI * 2);
      ctx.stroke();
      ctx.restore();
    });
    ctx.setLineDash([]);
    ctx.globalCompositeOperation = "source-over";
    requestAnimationFrame((t2) => this.frame(t2));
  }
}
