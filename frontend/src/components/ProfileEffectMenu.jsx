import { useEffect, useRef, useState } from "react";
import Icon from "./Icon";
import EffectStudio from "./EffectStudio";
import { getAllEffects, getEffectById, saveCustomEffect, setArtistEffect } from "../lib/profileEffects";
import { STARTER_TEMPLATES } from "../lib/effectBuiltins";

/* Corner button on the creator profile for picking or customizing this artist's effect. */
export default function ProfileEffectMenu({ artist, prefs }) {
  const [open, setOpen] = useState(false);
  const [studio, setStudio] = useState(null);
  const wrapRef = useRef(null);

  useEffect(() => {
    if (!open) return;
    function onDown(e) { if (!wrapRef.current?.contains(e.target)) setOpen(false); }
    function onKey(e) { if (e.key === "Escape") setOpen(false); }
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const current = prefs.artists[artist] ?? null;    // null = follow the default
  const fallbackName = getEffectById(prefs.fallback, prefs)?.name || "None";
  const effects = getAllEffects(prefs);
  const options = [
    { value: null, label: "Default", hint: `Follow Settings (${fallbackName})` },
    ...effects.map(e => ({ value: e.id, label: e.name, hint: e.hint || (e.custom ? "Custom effect" : "") })),
    { value: "none", label: "None", hint: "No effect for this artist" },
  ];

  function pick(value) {
    setOpen(false);
    setArtistEffect(artist, value);
  }

  function openStudio() {
    setOpen(false);
    const activeEff = getEffectById(current ?? prefs.fallback, prefs);
    if (activeEff?.custom) {
      setStudio(activeEff);
    } else if (activeEff) {
      setStudio({
        name: `${activeEff.name} (${artist})`.slice(0, 40),
        hint: activeEff.hint || "",
        html: activeEff.html || "",
        css: activeEff.css || "",
        js: activeEff.js || "",
      });
    } else {
      const blank = STARTER_TEMPLATES[0];
      setStudio({ name: "", hint: "", html: blank.html, css: blank.css, js: blank.js });
    }
  }

  async function handleSave(draft) {
    const saved = await saveCustomEffect(draft);
    setArtistEffect(artist, saved.id);
    setStudio(null);
  }

  return (
    <div className="pfx-menu" ref={wrapRef}>
      <button
        className={`pfx-toggle${open ? " active" : ""}`}
        onClick={() => setOpen(o => !o)}
        title="Profile effect for this artist"
      >
        <Icon name="sparkle" size={14} />
      </button>
      {open && (
        <div className="tag-picker-menu channel-status-menu">
          {options.map(o => (
            <button
              key={o.value || "default"}
              className={`tag-picker-option${o.value === current ? " is-on" : ""}`}
              onClick={() => pick(o.value)}
            >
              <span className="channel-status-check">{o.value === current && <Icon name="check" size={12} />}</span>
              <span className="channel-status-option">
                <span>{o.label}</span>
                <span className="channel-status-hint">{o.hint}</span>
              </span>
            </button>
          ))}
          <div style={{ height: 1, margin: "4px 6px", background: "var(--border)" }} />
          <button className="tag-picker-option" onClick={openStudio}>
            <span className="channel-status-check"><Icon name="code" size={12} /></span>
            <span className="channel-status-option">
              <span style={{ color: "var(--accent-text, var(--glow))" }}>Customize in Studio…</span>
              <span className="channel-status-hint">Tweak or create an effect live</span>
            </span>
          </button>
        </div>
      )}
      {studio && (
        <EffectStudio
          agentPath="/profile-effects/agent"
          initial={studio}
          onSave={handleSave}
          onCancel={() => setStudio(null)}
        />
      )}
    </div>
  );
}
