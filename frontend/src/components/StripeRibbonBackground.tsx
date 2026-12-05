"use client";

import { useEffect, useRef } from "react";

interface RibbonWaveConfig {
  offsetY: number;
  amplitude: number;
  wavelength: number;
  speed: number;
  phase: number;
  thickness: number;
  colors: [string, string, string];
  alpha: number;
}

const RIBBON_WAVES: RibbonWaveConfig[] = [
  {
    offsetY: 0.34,
    amplitude: 0.085,
    wavelength: 1.55,
    speed: 0.42,
    phase: 0.0,
    thickness: 0.36,
    colors: ["#635bff", "#8b5cf6", "#ff3d9a"],
    alpha: 0.72,
  },
  {
    offsetY: 0.46,
    amplitude: 0.1,
    wavelength: 1.25,
    speed: 0.34,
    phase: 1.3,
    thickness: 0.34,
    colors: ["#ff7a18", "#ff3d9a", "#8b5cf6"],
    alpha: 0.68,
  },
  {
    offsetY: 0.56,
    amplitude: 0.075,
    wavelength: 1.85,
    speed: 0.48,
    phase: 2.5,
    thickness: 0.32,
    colors: ["#ffb347", "#ff7a18", "#f43f5e"],
    alpha: 0.65,
  },
  {
    offsetY: 0.4,
    amplitude: 0.095,
    wavelength: 1.4,
    speed: 0.3,
    phase: 3.7,
    thickness: 0.28,
    colors: ["#8b5cf6", "#635bff", "#ffb347"],
    alpha: 0.58,
  },
  {
    offsetY: 0.62,
    amplitude: 0.07,
    wavelength: 1.65,
    speed: 0.38,
    phase: 4.9,
    thickness: 0.3,
    colors: ["#ff3d9a", "#f43f5e", "#635bff"],
    alpha: 0.55,
  },
];

interface StripeRibbonBackgroundProps {
  variant?: "hero" | "ambient";
}

export function StripeRibbonBackground({
  variant = "hero",
}: StripeRibbonBackgroundProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let rafId = 0;
    let width = 0;
    let height = 0;
    const reducedMotion =
      typeof window !== "undefined" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    function resize() {
      if (!canvas || !ctx) return;
      const rect = canvas.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = Math.max(1, Math.floor(rect.width));
      height = Math.max(1, Math.floor(rect.height));
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    function drawWave(wave: RibbonWaveConfig, t: number) {
      if (!ctx) return;
      const steps = 40;
      const startX = -width * 0.15;
      const endX = width * 1.15;
      const spanX = endX - startX;
      const ribbonHeight = height * wave.thickness;

      // Diagonal slope sweeping from lower-left-center toward upper-right
      const diagSlope = -0.38;

      const topPoints: Array<[number, number]> = [];
      const bottomPoints: Array<[number, number]> = [];

      for (let i = 0; i <= steps; i++) {
        const progress = i / steps;
        const x = startX + spanX * progress;
        const angle =
          progress * Math.PI * 2 * wave.wavelength +
          t * wave.speed +
          wave.phase;
        const secondaryAngle =
          progress * Math.PI * 2 * (wave.wavelength * 0.6) -
          t * wave.speed * 0.7 +
          wave.phase * 1.4;

        const centerY =
          height * (wave.offsetY + 0.18 + progress * diagSlope) +
          Math.sin(angle) * (height * wave.amplitude) +
          Math.cos(secondaryAngle) * (height * wave.amplitude * 0.45);

        const localThickness =
          ribbonHeight * (0.72 + 0.28 * Math.sin(angle * 0.8 + 0.7));

        topPoints.push([x, centerY - localThickness * 0.5]);
        bottomPoints.push([x, centerY + localThickness * 0.5]);
      }

      ctx.save();
      ctx.beginPath();
      ctx.moveTo(topPoints[0][0], topPoints[0][1]);
      for (let i = 1; i < topPoints.length; i++) {
        const prev = topPoints[i - 1];
        const curr = topPoints[i];
        const midX = (prev[0] + curr[0]) * 0.5;
        const midY = (prev[1] + curr[1]) * 0.5;
        ctx.quadraticCurveTo(prev[0], prev[1], midX, midY);
      }
      const lastTop = topPoints[topPoints.length - 1];
      ctx.lineTo(lastTop[0], lastTop[1]);

      for (let i = bottomPoints.length - 1; i >= 0; i--) {
        const curr = bottomPoints[i];
        if (i === bottomPoints.length - 1) {
          ctx.lineTo(curr[0], curr[1]);
        } else {
          const next = bottomPoints[i + 1];
          const midX = (next[0] + curr[0]) * 0.5;
          const midY = (next[1] + curr[1]) * 0.5;
          ctx.quadraticCurveTo(next[0], next[1], midX, midY);
        }
      }
      ctx.closePath();

      const grad = ctx.createLinearGradient(0, height * 0.85, width, height * 0.05);
      grad.addColorStop(0, wave.colors[0]);
      grad.addColorStop(0.5, wave.colors[1]);
      grad.addColorStop(1, wave.colors[2]);

      ctx.globalAlpha = wave.alpha;
      ctx.globalCompositeOperation = "multiply";
      ctx.fillStyle = grad;
      ctx.fill();
      ctx.restore();
    }

    function renderFrame(timestampMs: number) {
      if (!ctx) return;
      const t = timestampMs * 0.001;
      ctx.clearRect(0, 0, width, height);

      for (const wave of RIBBON_WAVES) {
        drawWave(wave, t);
      }

      // Soft left-edge white feathering in hero mode so editorial text stays high-contrast
      if (variant === "hero") {
        const leftMask = ctx.createLinearGradient(0, 0, width * 0.34, 0);
        leftMask.addColorStop(0, "rgba(255, 255, 255, 1)");
        leftMask.addColorStop(0.55, "rgba(255, 255, 255, 0.72)");
        leftMask.addColorStop(1, "rgba(255, 255, 255, 0)");
        ctx.fillStyle = leftMask;
        ctx.fillRect(0, 0, width * 0.36, height);
      }

      if (!reducedMotion) {
        rafId = window.requestAnimationFrame(renderFrame);
      }
    }

    resize();
    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(resize);
      observer.observe(canvas);
    } else {
      window.addEventListener("resize", resize);
    }

    rafId = window.requestAnimationFrame(renderFrame);

    return () => {
      if (rafId) window.cancelAnimationFrame(rafId);
      if (observer) {
        observer.disconnect();
      } else {
        window.removeEventListener("resize", resize);
      }
    };
  }, [variant]);

  return (
    <div
      className={`stripe-ribbon-layer ${variant === "ambient" ? "ambient" : ""}`}
      aria-hidden="true"
    >
      <canvas ref={canvasRef} className="stripe-ribbon-canvas" />
    </div>
  );
}
