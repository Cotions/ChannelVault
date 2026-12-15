import { useEffect, useRef, useState, useCallback } from "react";
import { usePlayer } from "./playerContext";
import { fmtTime } from "../lib/fmt";
import { chapterAt } from "../lib/chapters";
import Icon from "../components/Icon";

/* The player's own chrome, replacing the browser's.

   Native controls could not be made to tell the truth here. With an alternate
   soundtrack the picture is held muted, so the native speaker claims silence
   over sound that is plainly playing; the volume slider cannot go past 100% on
   a library full of quiet rips; and nothing in it knows what a segment is.
   This bar owns all three: one volume for whichever soundtrack is audible, the
   tagged parts of the video drawn straight into the scrub bar, and a track
   picker that also works from the mini player and from fullscreen.

   The playhead is written to the DOM from a rAF loop, not through state. The
   shell wraps every page, so re-rendering it sixty times a second to move one
   div would be paid for by the whole app. */

const SPEEDS = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];
const VOL_MAX = 3;      // 300%: the point of the graph is headroom past 100%
const HIDE_MS = 2200;   // idle pointer time before the bar fades while playing
const OSD_MS  = 650;    // how long a key's "+5s" / "120%" stays on the picture
// The file's real frame rate is not exposed to the page; 30 is close enough to
// land on the next frame for most of the library and never skips more than two.
const FRAME_SECS = 1 / 30;

// What the ? overlay lists, in the order a viewer looks for them.
const KEYS = [
  ["Space / K", "Play / pause"],
  ["← →",       "Back / forward 5s"],
  ["J L",       "Back / forward 10s"],
  [", .",       "One frame back / forward (pauses)"],
  ["↑ ↓",       "Volume"],
  ["M",         "Mute"],
  ["[ ]",       "Slower / faster"],
  ["Hold",      "Press and hold the picture for 2×"],
  ["0 – 9",     "Jump to 0% – 90%"],
  ["F",         "Fullscreen (or double-click)"],
  ["N P",       "Next / previous in the queue"],
  ["?",         "This list"],
  ["Gear",      "Speed, soundtrack, even out volume"],
];

const pct = (v, total) => `${Math.min(100, Math.max(0, total ? (v / total) * 100 : 0))}%`;

export default function PlayerControls({ compact = false }) {
  const player = usePlayer();
  const {
    videoRef, activeId, queue, segments, chapters, audioTracks, audioTrack, selectAudioTrack,
    volume, setVolume, muted, setMuted, levelling, setLevelling,
    rate, setRate, fullscreen, toggleFullscreen, seek, queueNext, queuePrev,
  } = player;

  const ctlRef   = useRef(null);
  const wakeRef  = useRef(null);
  const trackRef = useRef(null);
  const fillRef  = useRef(null);
  const bufRef   = useRef(null);
  const headRef  = useRef(null);
  const tipRef   = useRef(null);
  const timeRef  = useRef(null);
  const chapRef  = useRef(null);
  const chaptersRef = useRef(chapters);
  useEffect(() => { chaptersRef.current = chapters; }, [chapters]);
  const scrubRef = useRef(false);

  const [duration, setDuration] = useState(0);
  const [paused,   setPaused]   = useState(true);
  const [menu,     setMenu]     = useState(null);   // "speed" | "audio" | null
  const [idle,     setIdle]     = useState(false);
  const [osd,      setOsd]      = useState(null);   // { text, n }: n restarts the fade
  const [help,     setHelp]     = useState(false);
  const osdRef   = useRef(null);
  const idleRef  = useRef(null);   // the one timer that hides the bar
  const menuRef  = useRef(null);
  useEffect(() => { menuRef.current = menu; }, [menu]);

  // Duration and paused move rarely enough to live in state; position does not.
  useEffect(() => {
    const el = videoRef.current;
    if (!el) return;
    const read = () => {
      setDuration(Number.isFinite(el.duration) ? el.duration : 0);
      setPaused(el.paused);
      if (el.paused) { clearTimeout(idleRef.current); setIdle(false); }  // a paused bar never hides
      else wakeRef.current?.();                                          // playing again: start the countdown
    };
    read();
    const events = ["loadedmetadata", "durationchange", "play", "pause", "ended", "emptied"];
    events.forEach(e => el.addEventListener(e, read));
    return () => events.forEach(e => el.removeEventListener(e, read));
  }, [videoRef, activeId]);

  // Playhead, buffer and the clock, painted straight onto the nodes.
  // Each value is written only when it changed: a paused video, or the buffer
  // bar between downloads, would otherwise cost a style pass every frame.
  useEffect(() => {
    let raf, lastSec = -1, lastP = "", lastBuf = "", lastChaps = null, lastChap = -2;
    const paint = () => {
      const el = videoRef.current;
      const total = el && Number.isFinite(el.duration) ? el.duration : 0;
      if (el && total) {
        const p = pct(el.currentTime, total);
        if (p !== lastP) {
          lastP = p;
          if (fillRef.current) fillRef.current.style.width = p;
          if (headRef.current) headRef.current.style.left  = p;
        }
        const sec = Math.floor(el.currentTime);
        if (sec !== lastSec && timeRef.current) {
          lastSec = sec;
          timeRef.current.textContent = fmtTime(el.currentTime);
        }
        // The chapter playing now, beside the clock as YouTube has it.
        const chaps = chaptersRef.current;
        const ci = chapterAt(chaps, el.currentTime);
        if ((ci !== lastChap || chaps !== lastChaps) && chapRef.current) {
          lastChap = ci; lastChaps = chaps;
          chapRef.current.textContent = chaps?.[ci]?.title || "";
        }
        if (bufRef.current && el.buffered.length) {
          const b = pct(el.buffered.end(el.buffered.length - 1), total);
          if (b !== lastBuf) { lastBuf = b; bufRef.current.style.width = b; }
        }
      }
      raf = requestAnimationFrame(paint);
    };
    raf = requestAnimationFrame(paint);
    return () => cancelAnimationFrame(raf);
  }, [videoRef]);

  // Fade the bar out of the way while the video plays and the pointer rests.
  // One timer only: two of them racing means the bar hides while the pointer is
  // still moving, which reads as the hover doing nothing.
  const wake = useCallback(() => {
    setIdle(false);
    clearTimeout(idleRef.current);
    idleRef.current = setTimeout(() => {
      if (!videoRef.current?.paused && !menuRef.current) setIdle(true);
    }, HIDE_MS);
  }, [videoRef]);
  useEffect(() => { wakeRef.current = wake; }, [wake]);
  useEffect(() => () => clearTimeout(idleRef.current), []);

  // The bar stops taking the pointer once it has faded, so it cannot be the one
  // listening for the move that brings it back. The shell around it is: any
  // pointer over the picture wakes the chrome, leaving it is what hides it.
  useEffect(() => {
    const shell = ctlRef.current?.parentElement;
    if (!shell) return;
    const onMove  = () => wake();
    const onLeave = () => { if (!videoRef.current?.paused) setIdle(true); };
    shell.addEventListener("pointermove", onMove);
    shell.addEventListener("pointerleave", onLeave);
    return () => {
      shell.removeEventListener("pointermove", onMove);
      shell.removeEventListener("pointerleave", onLeave);
    };
  }, [wake, videoRef]);

  useEffect(() => { if (!menu) wakeRef.current?.(); }, [menu]);

  // Click away or Escape closes a menu. It used to close on pointerleave, which
  // ate the click: the pointer crossing the gap between the button and the item
  // left the menu, so the item was gone by the time the click landed.
  useEffect(() => {
    if (!menu) return;
    const onDown = e => { if (!e.target.closest?.(".cv-menu-wrap")) setMenu(null); };
    const onKey  = e => { if (e.key === "Escape") setMenu(null); };
    document.addEventListener("pointerdown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [menu]);

  const togglePlay = useCallback(() => {
    const el = videoRef.current;
    if (!el) return;
    if (el.paused) el.play().catch(() => {}); else el.pause();
  }, [videoRef]);

  // A key does its thing out of sight when the bar has faded; say what it did.
  const flash = useCallback((text) => {
    setOsd(o => ({ text, n: (o?.n || 0) + 1 }));
    clearTimeout(osdRef.current);
    osdRef.current = setTimeout(() => setOsd(null), OSD_MS);
  }, []);
  useEffect(() => () => clearTimeout(osdRef.current), []);

  const nudge = useCallback((secs) => {
    const el = videoRef.current;
    if (!el) return;
    seek(el.currentTime + secs, { play: !el.paused });
    flash(`${secs > 0 ? "+" : "−"}${Math.abs(secs)}s`);
  }, [videoRef, seek, flash]);

  const frameStep = useCallback((dir) => {
    const el = videoRef.current;
    if (!el) return;
    el.pause();
    const end = Number.isFinite(el.duration) ? el.duration : Infinity;
    el.currentTime = Math.min(end, Math.max(0, el.currentTime + dir * FRAME_SECS));
    flash(dir > 0 ? "+1 frame" : "−1 frame");
  }, [videoRef, flash]);

  // ---- scrubbing ----------------------------------------------------------
  const fracAt = (e) => {
    const r = trackRef.current.getBoundingClientRect();
    return Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
  };
  function scrubTo(e) {
    const el = videoRef.current;
    if (!el || !duration) return;
    el.currentTime = fracAt(e) * duration;
  }
  function onScrubDown(e) {
    if (!duration) return;
    scrubRef.current = true;
    e.currentTarget.classList.add("is-scrubbing");
    e.currentTarget.setPointerCapture(e.pointerId);
    scrubTo(e);
  }
  function onScrubMove(e) {
    if (scrubRef.current) scrubTo(e);
    const tip = tipRef.current;
    if (!tip || !duration) return;
    const f = fracAt(e);
    const at = f * duration;
    // Shortest match wins, the same one that paints on top at that spot.
    const seg = (segments || [])
      .filter(s => at >= s.start_secs && at <= s.end_secs)
      .sort((a, b) => (a.end_secs - a.start_secs) - (b.end_secs - b.start_secs))[0];
    // No part there: the chapter, as YouTube's tooltip shows it.
    const label = seg ? seg.title || seg.tags?.[0]?.name || "part" : chapters?.[chapterAt(chapters, at)]?.title;
    tip.textContent = label ? `${fmtTime(at)} · ${label}` : fmtTime(at);
    tip.style.left = `${f * 100}%`;
    tip.style.opacity = 1;
  }
  function onScrubUp(e) {
    scrubRef.current = false;
    e.currentTarget.classList.remove("is-scrubbing");
  }
  function onScrubLeave() { if (tipRef.current) tipRef.current.style.opacity = 0; }

  // ---- keyboard -----------------------------------------------------------
  useEffect(() => {
    function onKey(e) {
      if (!activeId || e.metaKey || e.ctrlKey || e.altKey) return;
      if (help && e.key === "Escape") { setHelp(false); e.preventDefault(); return; }
      const t = e.target;
      // The volume slider keeps focus after a drag; arrows there would nudge
      // the volume instead of seeking, so a range input does not count as typing.
      const typing = t?.tagName === "INPUT" && t.type !== "range";
      if (t && (typing || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
      // Space/Enter on a focused button or link presses it; taking the key
      // would toggle play and swallow the press.
      if ((e.key === " " || e.key === "Enter") && t?.closest?.("button, a[href], [role=button], [role=link], [role=menuitem]")) return;
      // In the miniplayer the page around it is what's being read: arrows
      // up/down scroll it rather than change the volume.
      if (compact && (e.key === "ArrowUp" || e.key === "ArrowDown")) return;
      const el = videoRef.current;
      if (!el) return;
      const step = v => {
        const next = Math.min(VOL_MAX, Math.max(0, +(volume + v).toFixed(2)));
        setVolume(next);
        flash(`${Math.round(next * 100)}%`);
      };
      const speed = r => { setRate(r); flash(`${r}×`); };
      switch (e.key) {
        case " ": case "k": togglePlay(); break;
        case "ArrowLeft":  nudge(-5);  break;
        case "ArrowRight": nudge(5);   break;
        case "j": nudge(-10); break;
        case "l": nudge(10);  break;
        case "ArrowUp":   step(0.05);  setMuted(false); break;
        case "ArrowDown": step(-0.05); break;
        case "m": setMuted(!muted); flash(muted ? "Sound on" : "Muted"); break;
        case "f": toggleFullscreen(); break;
        case "n": if (queue) queueNext(); break;
        case "p": if (queue) queuePrev(); break;
        case "[": speed(SPEEDS[Math.max(0, SPEEDS.indexOf(rate) - 1)] || 0.5); break;
        case "]": speed(SPEEDS[Math.min(SPEEDS.length - 1, SPEEDS.indexOf(rate) + 1)] || 2); break;
        case ",": frameStep(-1); break;
        case ".": frameStep(1);  break;
        // The list needs the room of the full player; in the mini one ? is the page's.
        case "?": if (compact) return; setHelp(h => !h); break;
        default:
          if (/^[0-9]$/.test(e.key) && el.duration) seek((+e.key / 10) * el.duration, { play: !el.paused });
          else return;
      }
      e.preventDefault();
      wake();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [activeId, videoRef, volume, muted, rate, queue, togglePlay, nudge, frameStep, seek, flash, help,
      setVolume, setMuted, setRate, toggleFullscreen, queueNext, queuePrev, wake, compact]);

  const total    = duration || 0;
  const volPct   = Math.round((muted ? 0 : volume) * 100);
  const boosted  = !muted && volume > 1.01;
  const tracks   = audioTracks || [];

  return (
    <>
    {osd && <div key={osd.n} className="cv-osd">{osd.text}</div>}
    {/* The mini player has no room for it. */}
    {help && !compact && (
      <div className="cv-keys" onClick={() => setHelp(false)}>
        <div className="cv-keys-card" onClick={e => e.stopPropagation()}>
          <div className="cv-keys-head">
            Keyboard shortcuts
            <button className="cv-btn" onClick={() => setHelp(false)} title="Close (Esc)">
              <Icon name="close" size={14} />
            </button>
          </div>
          <dl className="cv-keys-list">
            {KEYS.map(([k, what]) => (
              <div key={k}><dt>{k}</dt><dd>{what}</dd></div>
            ))}
          </dl>
        </div>
      </div>
    )}
    <div
      ref={ctlRef}
      className={`cv-ctl${compact ? " cv-ctl-compact" : ""}${idle && !paused && !menu ? " is-idle" : ""}`}
    >
      <div
        className="cv-scrub"
        ref={trackRef}
        onPointerDown={onScrubDown}
        onPointerMove={onScrubMove}
        onPointerUp={onScrubUp}
        onPointerCancel={onScrubUp}
        onPointerLeave={onScrubLeave}
        role="slider"
        aria-label="Seek"
        aria-valuemin={0}
        aria-valuemax={Math.round(total)}
        tabIndex={-1}
      >
        <div className="cv-scrub-buf"  ref={bufRef} />
        <div className="cv-scrub-fill" ref={fillRef} />
        {/* The tagged parts of the video, on the bar itself rather than only in
            the timeline below, so they are reachable from mini and fullscreen.
            Drawn over the fill and half transparent, so progress still shows
            through the parts that have been played. */}
        {total > 0 && [...(segments || [])]
          .sort((a, b) => (b.end_secs - b.start_secs) - (a.end_secs - a.start_secs))
          .map(s => (
          <div
            key={s.id}
            className="cv-scrub-seg"
            style={{
              left:  pct(s.start_secs, total),
              width: pct(Math.max(1, s.end_secs - s.start_secs), total),
              background: s.tags?.[0]?.color || "var(--muted)",
            }}
          />
        ))}
        {/* Chapter starts cut small gaps into the bar, like YouTube's. */}
        {total > 0 && (chapters || []).filter(c => c.start > 0 && c.start < total).map(c => (
          <div key={c.start} className="cv-scrub-tick" style={{ left: pct(c.start, total) }} />
        ))}
        <div className="cv-scrub-head" ref={headRef} />
        <div className="cv-scrub-tip"  ref={tipRef} />
      </div>

      <div className="cv-ctl-row">
        <button className="cv-btn" onClick={togglePlay} title={paused ? "Play (space)" : "Pause (space)"}>
          <Icon name={paused ? "play" : "pause"} size={16} className={paused ? "icon-fill" : ""} />
        </button>
        {!compact && (
          <>
            <button className="cv-btn cv-skip" onClick={() => nudge(-10)} title="Back 10s (J)" aria-label="Back 10 seconds">
              <Icon name="back10" size={19} />
            </button>
            <button className="cv-btn cv-skip" onClick={() => nudge(10)} title="Forward 10s (L)" aria-label="Forward 10 seconds">
              <Icon name="fwd10" size={19} />
            </button>
          </>
        )}
        <span className="cv-time">
          <b ref={timeRef}>0:00</b>
          <span className="cv-time-sep">/</span>
          {fmtTime(total)}
        </span>
        {chapters?.length > 0 && <span className="cv-chapter" ref={chapRef} />}

        <span className="cv-ctl-gap" />

        <span className={`cv-vol${boosted ? " is-boosted" : ""}`}>
          <button
            className="cv-btn"
            onClick={() => setMuted(!muted)}
            title={muted ? "Unmute (M)" : "Mute (M)"}
          >
            <Icon name={muted || volume === 0 ? "volumeOff" : "volume"} size={16} />
          </button>
          <input
            type="range" min="0" max={VOL_MAX} step="0.01"
            value={muted ? 0 : volume}
            style={{ "--vol": (muted ? 0 : volume) / VOL_MAX }}
            // 100% is where the file's own level sits; make it easy to land on.
            onChange={e => {
              const v = +e.target.value;
              setVolume(Math.abs(v - 1) < 0.06 ? 1 : v);
              setMuted(false);
            }}
            aria-label="Volume"
            title="Volume. Past 100% the sound runs through a gain stage — turn the leveller on if it distorts."
          />
          {(boosted || muted) && <span className="cv-vol-num">{volPct}%</span>}
        </span>

        {/* One gear for the settings a viewer touches now and then, the way
            every video player does it, instead of a row of text buttons. */}
        <span className="cv-menu-wrap">
          <button
            className={`cv-btn cv-gear${menu === "settings" ? " is-open" : ""}`}
            onClick={() => setMenu(m => (m === "settings" ? null : "settings"))}
            title="Settings: speed, soundtrack, even out volume"
            aria-label="Settings"
            aria-expanded={menu === "settings"}
          >
            <Icon name="settings" size={16} />
            {(rate !== 1 || levelling || audioTrack) && <span className="cv-gear-dot" />}
          </button>
          {menu === "settings" && (
            <div className="cv-menu cv-settings">
              <div className="cv-menu-label">Speed</div>
              <div className="cv-speeds">
                {SPEEDS.map(sp => (
                  <button
                    key={sp}
                    className={`cv-speed${sp === rate ? " is-on" : ""}`}
                    onClick={() => setRate(sp)}
                  >
                    {sp === 1 ? "Normal" : `${sp}×`}
                  </button>
                ))}
              </div>
              <button
                className={`cv-menu-item cv-toggle${levelling ? " is-on" : ""}`}
                onClick={() => setLevelling(!levelling)}
                title="Lifts quiet passages and holds the peaks down. Worth it on quiet rips and past 100% volume."
              >
                <span className="cv-toggle-text">Even out volume</span>
                <span className={`cv-switch${levelling ? " is-on" : ""}`} aria-hidden="true" />
              </button>
              {tracks.length > 0 && (
                <>
                  <div className="cv-menu-label">Soundtrack</div>
                  <button
                    className={`cv-menu-item${audioTrack ? "" : " is-on"}`}
                    onClick={() => { selectAudioTrack(null); setMenu(null); }}
                  >
                    <span className="cv-check">{audioTrack ? null : <Icon name="check" size={13} />}</span> Original
                  </button>
                  {tracks.map(t => (
                    <button
                      key={t.id}
                      className={`cv-menu-item${audioTrack?.id === t.id ? " is-on" : ""}`}
                      disabled={t.missing}
                      onClick={() => { selectAudioTrack(t); setMenu(null); }}
                    >
                      <span className="cv-check">{audioTrack?.id === t.id ? <Icon name="check" size={13} /> : null}</span> {t.label}
                    </button>
                  ))}
                </>
              )}
              {!compact && (
                <button className="cv-menu-item cv-keys-link" onClick={() => { setHelp(true); setMenu(null); }}>
                  Keyboard shortcuts <kbd>?</kbd>
                </button>
              )}
            </div>
          )}
        </span>
        {rate !== 1 && <span className="cv-rate">{rate}×</span>}

        <button className="cv-btn" onClick={toggleFullscreen} title={fullscreen ? "Leave fullscreen (F)" : "Fullscreen (F)"}>
          <Icon name="expand" size={16} />
        </button>
      </div>
    </div>
    </>
  );
}
