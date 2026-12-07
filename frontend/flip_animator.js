/* 流水线协同 · FLIP (First-Last-Invert-Play) 60fps 硬件加速布局动效引擎（100% 离线原生 ES6） */

(() => {
  "use strict";

  const DEFAULT_EASING = "cubic-bezier(0.22, 1, 0.36, 1)";

  class FlipAnimator {
    constructor() {
      this._firstRects = new Map();
    }

    _resolveElements(target) {
      if (!target) return [];
      if (typeof target === "string") {
        return Array.from(document.querySelectorAll(target));
      }
      if (target instanceof Element) {
        return [target];
      }
      return Array.from(target).filter((el) => el instanceof Element);
    }

    _getKey(el, fallbackIdx) {
      return el.getAttribute("data-flip-id") || el.id || `el_${fallbackIdx}`;
    }

    /**
     * First：在 DOM 变更前采集所有受影响卡片的屏幕坐标与尺寸。
     */
    capture(target) {
      this._firstRects.clear();
      const els = this._resolveElements(target);
      els.forEach((el, idx) => {
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) return;
        this._firstRects.set(this._getKey(el, idx), {
          left: rect.left,
          top: rect.top,
          width: rect.width,
          height: rect.height,
        });
      });
      return this;
    }

    /**
     * Last -> Invert -> Play：仅对 transform 与 opacity 执行 Web Animations API 硬件加速补间。
     */
    play(target, options = {}) {
      const duration = Number(options.duration || 360);
      const easing = options.easing || DEFAULT_EASING;
      const animateScale = Boolean(options.scale);
      const els = this._resolveElements(target);

      els.forEach((el, idx) => {
        const key = this._getKey(el, idx);
        const first = this._firstRects.get(key);
        const last = el.getBoundingClientRect();
        if (last.width === 0 && last.height === 0) return;

        if (!first) {
          // 新加入元素执行轻柔淡入上浮
          if (typeof el.animate === "function") {
            el.animate(
              [
                { opacity: 0, transform: "translate3d(0, 10px, 0) scale(0.98)" },
                { opacity: 1, transform: "translate3d(0, 0, 0) scale(1)" },
              ],
              { duration: Math.min(duration, 280), easing }
            );
          }
          return;
        }

        const dx = first.left - last.left;
        const dy = first.top - last.top;
        const sx = animateScale && last.width ? first.width / last.width : 1;
        const sy = animateScale && last.height ? first.height / last.height : 1;

        if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5 && Math.abs(sx - 1) < 0.01 && Math.abs(sy - 1) < 0.01) {
          return;
        }

        if (typeof el.getAnimations === "function") {
          el.getAnimations().forEach((anim) => anim.cancel());
        }
        if (typeof el.animate === "function") {
          el.animate(
            [
              {
                transformOrigin: "top left",
                transform: `translate3d(${dx}px, ${dy}px, 0) scale(${sx}, ${sy})`,
              },
              {
                transformOrigin: "top left",
                transform: "translate3d(0, 0, 0) scale(1, 1)",
              },
            ],
            { duration, easing }
          );
        }
      });

      this._firstRects.clear();
    }

    /**
     * 硬件加速轻弹脉冲反馈（用于协调员切换、工具吸附等即时触感反馈）。
     */
    pulse(target, options = {}) {
      const el = typeof target === "string" ? document.querySelector(target) : target;
      if (!el || typeof el.animate !== "function") return;
      if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        return;
      }
      const duration = options.duration || 260;
      const easing = options.easing || DEFAULT_EASING;
      if (typeof el.getAnimations === "function") {
        el.getAnimations().forEach((anim) => anim.cancel());
      }
      el.animate(
        [
          { transform: "scale(1)" },
          { transform: "scale(1.045)" },
          { transform: "scale(1)" },
        ],
        { duration, easing }
      );
    }

    /**
     * 语法糖：传入选择器和 DOM 变更回调，自动完成 First -> Mutate -> Last -> Invert -> Play。
     */
    run(targetSelector, mutateFn, options = {}) {
      this.capture(targetSelector);
      mutateFn();
      this.play(targetSelector, options);
    }
  }

  window.FlipAnimator = FlipAnimator;
  window.flipAnimator = new FlipAnimator();
})();
