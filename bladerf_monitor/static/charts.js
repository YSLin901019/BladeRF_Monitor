// 以「第幾張」為橫軸的折線／堆疊圖（YOLO 頁用）；以時間為橫軸的趨勢圖在 app.js 的 lineChart。
"use strict";

const ChartKit = (() => {
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

  function niceStep(max, ticks) {
    const raw = max / ticks;
    const mag = Math.pow(10, Math.floor(Math.log10(raw || 1)));
    for (const m of [1, 2, 2.5, 5, 10]) if (raw <= m * mag) return m * mag;
    return 10 * mag;
  }

  function fmt(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    const a = Math.abs(v);
    return a >= 100 ? v.toFixed(0) : a >= 10 ? v.toFixed(1) : v.toFixed(2);
  }

  function withAlpha(hex, a) {
    const n = parseInt(hex.slice(1), 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
  }

  class TimeChart {
    // series: [{key, label, color}]; opts: {stack, yMax, unit, xLabel}
    constructor(canvas, series, opts = {}) {
      this.canvas = canvas;
      this.series = series;
      this.opts = Object.assign({ stack: false, unit: "", yMax: null, xLabel: (p) => `#${p.x}` }, opts);
      this.points = [];
      this.hoverIdx = null;
      canvas.addEventListener("mousemove", (e) => this._hover(e));
      canvas.addEventListener("mouseleave", () => { this.hoverIdx = null; tooltip(null); this.draw(); });
      new ResizeObserver(() => this.draw()).observe(canvas);
    }

    setData(points) { this.points = points; this.draw(); }

    _layout() {
      const dpr = window.devicePixelRatio || 1;
      const w = this.canvas.clientWidth, h = this.canvas.clientHeight || +this.canvas.getAttribute("height");
      if (this.canvas.width !== Math.round(w * dpr) || this.canvas.height !== Math.round(h * dpr)) {
        this.canvas.width = Math.round(w * dpr);
        this.canvas.height = Math.round(h * dpr);
      }
      return { dpr, w, h, l: 44, r: 10, t: 8, b: 22 };
    }

    _stackValues(p) {
      let acc = 0;
      return this.series.map((s) => { acc += p[s.key] || 0; return acc; });
    }

    draw() {
      const ctx = this.canvas.getContext("2d");
      const L = this._layout();
      ctx.setTransform(L.dpr, 0, 0, L.dpr, 0, 0);
      ctx.clearRect(0, 0, L.w, L.h);
      const pts = this.points;
      const pw = L.w - L.l - L.r, ph = L.h - L.t - L.b;
      let maxV = 0;
      for (const p of pts) {
        if (this.opts.stack) maxV = Math.max(maxV, this._stackValues(p).at(-1));
        else for (const s of this.series) maxV = Math.max(maxV, p[s.key] || 0);
      }
      if (this.opts.yMax) maxV = this.opts.yMax;
      const step = niceStep(maxV || 1, 4);
      const yTop = Math.max(step, Math.ceil((maxV || 1) / step) * step);
      const y = (v) => L.t + ph - (v / yTop) * ph;
      const n = pts.length;
      const x = (i) => L.l + (n <= 1 ? pw : (i / (n - 1)) * pw);

      // 格線與 y 軸刻度（hairline，recessive）
      ctx.font = "11px system-ui, sans-serif";
      ctx.fillStyle = css("--muted");
      ctx.textAlign = "right"; ctx.textBaseline = "middle";
      for (let v = 0; v <= yTop + 1e-9; v += step) {
        ctx.strokeStyle = v === 0 ? css("--line") : css("--grid");
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(L.l, Math.round(y(v)) + 0.5); ctx.lineTo(L.l + pw, Math.round(y(v)) + 0.5); ctx.stroke();
        ctx.fillText(fmt(v), L.l - 6, y(v));
      }
      if (n === 0) {
        ctx.textAlign = "center"; ctx.fillText("尚無資料", L.l + pw / 2, L.t + ph / 2);
        return;
      }
      ctx.textAlign = "left"; ctx.textBaseline = "top";
      ctx.fillText(this.opts.xLabel(pts[0]), L.l, L.t + ph + 6);
      ctx.textAlign = "right";
      ctx.fillText(this.opts.xLabel(pts[n - 1]), L.l + pw, L.t + ph + 6);

      if (this.opts.stack) {
        const stacks = pts.map((p) => this._stackValues(p));
        for (let k = this.series.length - 1; k >= 0; k--) {
          const color = this.series[k].color;
          ctx.beginPath();
          for (let i = 0; i < n; i++) ctx.lineTo(x(i), y(stacks[i][k]));
          for (let i = n - 1; i >= 0; i--) ctx.lineTo(x(i), y(k ? stacks[i][k - 1] : 0));
          ctx.closePath();
          ctx.fillStyle = withAlpha(color, 0.22);
          ctx.fill();
          this._line(ctx, n, x, (i) => y(stacks[i][k]), color);
        }
      } else {
        for (const s of this.series) {
          const color = s.color;
          this._line(ctx, n, x, (i) => y(pts[i][s.key] || 0), color);
        }
      }

      if (this.hoverIdx !== null && this.hoverIdx < n) {
        const hx = x(this.hoverIdx);
        ctx.strokeStyle = css("--muted"); ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(hx + 0.5, L.t); ctx.lineTo(hx + 0.5, L.t + ph); ctx.stroke();
        const vals = this.opts.stack ? this._stackValues(pts[this.hoverIdx]) : this.series.map((s) => pts[this.hoverIdx][s.key] || 0);
        this.series.forEach((s, k) => {
          ctx.beginPath(); ctx.arc(hx, y(vals[k]), 4, 0, Math.PI * 2);
          ctx.fillStyle = s.color; ctx.fill();
          ctx.lineWidth = 2; ctx.strokeStyle = css("--panel"); ctx.stroke();
        });
      }
      this._geom = { L, pw, n, x };
    }

    _line(ctx, n, x, yf, color) {
      ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.lineCap = "round";
      ctx.beginPath();
      for (let i = 0; i < n; i++) ctx.lineTo(x(i), yf(i));
      ctx.stroke();
    }

    _hover(e) {
      const g = this._geom;
      if (!g || !g.n) return;
      const rect = this.canvas.getBoundingClientRect();
      const px = e.clientX - rect.left;
      const idx = g.n <= 1 ? 0 : Math.round(((px - g.L.l) / g.pw) * (g.n - 1));
      this.hoverIdx = Math.max(0, Math.min(g.n - 1, idx));
      const p = this.points[this.hoverIdx];
      const lines = [`${this.opts.xLabel(p)}${p.fc ? ` · ${p.fc} MHz` : ""}`,
        ...this.series.map((s) => `${s.label}: ${fmt(p[s.key] || 0)} ${this.opts.unit}`)];
      if (this.opts.stack) lines.push(`合計: ${fmt(this._stackValues(p).at(-1))} ${this.opts.unit}`);
      tooltip(e, lines.join("\n"));
      this.draw();
    }
  }

  return { TimeChart, fmt };
})();
