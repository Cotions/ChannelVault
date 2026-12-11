import { useEffect, useRef, useState } from "react";
import { getEffectById, useEffectPrefs } from "../lib/profileEffects";
import CustomEffectFrame from "./CustomEffectFrame";

// Decorative overlay on the creator profile panel. Measures the panel and
// hands its size and safe zone to the chosen built-in or custom effect.
export default function ProfileEffect({ effect, seed }) {
  const prefs = useEffectPrefs();
  const ref = useRef(null);
  const [size, setSize] = useState(null);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      const width = el.clientWidth, height = el.clientHeight;
      if (!width || !height) return;
      const box = el.getBoundingClientRect();
      const id = el.parentElement?.querySelector(".creator-profile-id")?.getBoundingClientRect();
      const avoid = id && {
        x1: 0,
        x2: Math.min(width, Math.round(id.right - box.left + 16)),
        y1: Math.max(0, Math.round(id.top - box.top - 8)),
        y2: Math.min(height, Math.round(id.bottom - box.top + 12)),
      };
      setSize(s => (s && Math.abs(s.w - width) < 40 && Math.abs(s.h - height) < 40 && s.avoid?.x2 === avoid?.x2
        ? s : { w: width, h: height, avoid }));
    };
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    const id = el.parentElement?.querySelector(".creator-profile-id");
    if (id) ro.observe(id);
    measure();
    return () => ro.disconnect();
  }, []);

  const item = typeof effect === "object" ? effect : getEffectById(effect, prefs);
  return (
    <div className="pfx" ref={ref} aria-hidden="true">
      {item && size && (
        <CustomEffectFrame
          key={`${item.id}:${item.html?.length}:${item.css?.length}:${item.js?.length}`}
          effect={item}
          seed={seed}
          w={size.w}
          h={size.h}
          avoid={size.avoid}
        />
      )}
    </div>
  );
}
