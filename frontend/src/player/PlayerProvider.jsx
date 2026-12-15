import { useRef, useState, useEffect, useCallback, useMemo } from "react";
import { useNavigate } from "react-router-dom";
import { streamUrl, thumbUrl, audioTrackUrl, postWatchProgress, watchBeacon, getResumePoint } from "../lib/api";
import { fmtTime } from "../lib/fmt";
import { PlayerCtx } from "./playerContext";
import * as graph from "./audioGraph";
import QueueBar from "./QueueBar";
import PlayerControls from "./PlayerControls";
import Icon from "../components/Icon";

// Past this much apart, an alternate soundtrack is audibly off the picture.
const AUDIO_DRIFT = 0.25;
// Press and hold on the picture to run it fast until let go.
const HOLD_MS   = 350;
const HOLD_RATE = 2;
const DOUBLE_TAP_MS = 280;   // second tap within this is a double tap
const TAP_SEEK_SECS = 10;
const RESUME_NOTE_MS = 8000;   // how long "Resumed at…" stays up

// Shared empty list, so "nothing published for this video" is the same value each render.
const NONE = [];

// An element leaving the page keeps its decoder, its buffered media and its
// connection to the stream until it is collected, and one routed into the
// WebAudio graph is never collected at all: the graph holds it. Unhook it and
// drop its source so closing the player really lets go of the video.
function release(el) {
  if (!el) return;
  graph.detach(el);
  try {
    el.removeAttribute("src");
    el.load();
  } catch { /* already torn down */ }
}

const fresh = () => ({ watched: 0, lastTime: null, sessionId: null, completed: false, reported: 0, posting: false });

// Volume outlives the page: a library that plays quiet plays quiet every night.
const readStored = (key, fallback) => {
  const raw = localStorage.getItem(key);
  if (raw == null) return fallback;
  const n = parseFloat(raw);
  return Number.isFinite(n) ? n : fallback;
};

export default function PlayerProvider({ onCompleted, children }) {
  const navigate = useNavigate();
  const [activeId,    setActiveId]    = useState(null);
  // Bumped when the file under the stream was rewritten: a new URL makes the
  // browser fetch it again instead of reusing ranges of the old bytes.
  const [srcRev,      setSrcRev]      = useState(0);
  const [title,       setTitle]       = useState("");
  const [mode,        setMode]        = useState("inline"); // "inline" | "mini"
  const [poster,      setPoster]      = useState(null);
  const [error,       setError]       = useState(false);
  const [completedId, setCompletedId] = useState(null);
  // Segment play mode: { items, idx, orig, meta: {tagId, tagName, color}, shuffle, loop } | null
  const [queue,       setQueue]       = useState(null);
  // Alternate soundtrack for the current video, or null for the file's own audio.
  const [audioTrack,  setAudioTrack]  = useState(null);
  // What the pages publish for the controls to draw: this video's parts and the
  // soundtracks attached to it. The bar lives above every page, so it cannot go
  // and fetch them itself without duplicating the page's request. Both carry the
  // video they describe, because a page's fetch and the player's own switch land
  // in whichever order the network decides.
  const [segments,    setSegments]    = useState({ id: null, list: [] });
  const [chapters,    setChapters]    = useState({ id: null, list: [] });
  const [audioTracks, setAudioTracks] = useState({ id: null, list: [] });
  // One loudness for whichever soundtrack is audible. Past 1 it is carried by
  // the WebAudio graph, which is the only way past the element's ceiling.
  const [volume,      setVolumeState]   = useState(() => readStored("cv.volume", 1));
  const [muted,       setMuted]         = useState(false);
  const [levelling,   setLevellingState] = useState(() => localStorage.getItem("cv.levelling") === "1");
  // Speed outlives the page too; anything stored outside the menu's range is junk.
  const [rate,        setRateState]   = useState(() => {
    const r = readStored("cv.rate", 1);
    return r >= 0.25 && r <= 4 ? r : 1;
  });
  const [fullscreen,  setFullscreen]  = useState(false);
  const [holding,     setHolding]     = useState(false);

  const videoRef = useRef(null);
  const audioRef = useRef(null);
  const shellRef = useRef(null);
  const dockRef  = useRef(null);   // the placeholder slot on the video page
  const watchRef = useRef(fresh());
  // The library this tab's sessions live in, as the backend reported it. Sent back
  // with every post so a profile switch elsewhere can't redirect them.
  const profileRef = useRef(null);

  // Stable mirrors so the rAF loop / context callbacks read latest without re-subscribing.
  const activeIdRef    = useRef(null);
  const modeRef        = useRef("inline");
  const onCompletedRef = useRef(onCompleted);
  const queueRef       = useRef(null);
  const pendingSeekRef = useRef(null);   // seconds to jump to once the next file has metadata
  const advancingRef   = useRef(false);  // one advance per item end
  const queueLoadRef   = useRef(false);  // true while the queue itself switches video
  const fsRef          = useRef(false);  // fullscreen, read by the placement loop
  useEffect(() => { activeIdRef.current = activeId; }, [activeId]);
  useEffect(() => { modeRef.current = mode; }, [mode]);
  useEffect(() => { onCompletedRef.current = onCompleted; }, [onCompleted]);
  useEffect(() => { queueRef.current = queue; }, [queue]);

  // Alternate audio: the video plays silent and a parallel <audio> element
  // carries the sound. Every transport the user touches (play, pause, seek,
  // speed) is mirrored onto it, and drift is pulled back on the tick.
  const trackRef    = useRef(null);   // latest audioTrack, for the handlers
  const lastAudioEl = useRef(null);   // the element the graph is hooked into
  // Callback refs: React hands them null as the element unmounts, which is the
  // moment to release it (the shell closing, a soundtrack switched off).
  const setVideoEl = useCallback((el) => {
    if (el) { videoRef.current = el; return; }
    release(videoRef.current);
    videoRef.current = null;
  }, []);
  const setAudioEl = useCallback((el) => {
    if (el) { audioRef.current = el; return; }
    const old = audioRef.current;
    if (lastAudioEl.current === old) lastAudioEl.current = null;
    release(old);
    audioRef.current = null;
  }, []);
  useEffect(() => { trackRef.current = audioTrack; }, [audioTrack]);

  const syncAudio = useCallback((force = false) => {
    const v = videoRef.current, a = audioRef.current, track = trackRef.current;
    if (!v || !a || !track) return;
    // A positive offset_secs delays the sound ("Sound later"): the file's
    // second 0 plays at the video's second `offset_secs`. Before that the
    // soundtrack hasn't started; timeupdate calls back in and starts it.
    if (a.playbackRate !== v.playbackRate) a.playbackRate = v.playbackRate;
    const target = v.currentTime - (track.offset_secs || 0);
    if (target < 0) {
      if (!a.paused) a.pause();
      if (a.currentTime !== 0) a.currentTime = 0;
      return;
    }
    // Past the soundtrack's end (a shorter file, or sound shifted earlier):
    // stay silent. play() on an ended element would restart it from 0.
    if (Number.isFinite(a.duration) && target >= a.duration) {
      if (!a.paused) a.pause();
      return;
    }
    // Starting from paused (first play, or after the pre-offset wait) lands
    // exactly on target rather than inheriting up to AUDIO_DRIFT of lag.
    if (force || (a.paused && !v.paused) || Math.abs(a.currentTime - target) > AUDIO_DRIFT) a.currentTime = target;
    if (v.paused || v.ended) { if (!a.paused) a.pause(); }
    else if (a.paused) a.play().catch(() => {});
  }, []);

  const selectAudioTrack = useCallback((track) => setAudioTrack(track || null), []);

  // Building the graph is only safe under a gesture: an AudioContext created
  // cold starts suspended, and a suspended context on the output path is
  // silence, not merely no boost. A stored boost from last night must therefore
  // wait for the first play or the first touch of the volume.
  const gestureRef = useRef(false);
  const setVolume = useCallback((v) => { gestureRef.current = true; setVolumeState(v); }, []);
  const setLevelling = useCallback((on) => { gestureRef.current = true; setLevellingState(on); }, []);

  const publishSegments    = useCallback((id, list) => setSegments({ id, list: list || [] }), []);
  const publishChapters    = useCallback((id, list) => setChapters({ id, list: list || [] }), []);
  const publishAudioTracks = useCallback((id, list) => setAudioTracks({ id, list: list || [] }), []);

  // ---- loudness -----------------------------------------------------------
  // One place decides how loud everything is. Below 100% with the leveller off
  // the elements do it themselves and no AudioContext is ever created; the
  // moment either is asked for, both elements move into the graph for good.
  const applyAudio = useCallback(() => {
    const v = videoRef.current, a = audioRef.current;
    if (!v) return;
    const wantGraph = (volume > 1 || levelling) && (gestureRef.current || !v.paused);
    if ((wantGraph || graph.live()) && graph.ensure() && graph.attach(v)) {
      // A track's <audio> is keyed by track id, so switching tracks replaces the
      // element; unhook the old one or its branch of the graph outlives it.
      if (lastAudioEl.current && lastAudioEl.current !== a) graph.detach(lastAudioEl.current);
      lastAudioEl.current = a;
      if (a) graph.attach(a);
      graph.resume();
      graph.setLevelling(levelling);
      graph.setVolume(muted ? 0 : volume);
      // Two ways to silence the picture under an alternate track: the element's
      // own mute and its branch of the graph. Which one bites depends on the
      // browser, so both are set.
      graph.elementGain(v, audioTrack ? 0 : 1);
      v.muted  = !!audioTrack;
      v.volume = 1;
      if (a) { graph.elementGain(a, 1); a.muted = false; a.volume = 1; }
    } else {
      v.volume = Math.min(1, volume);
      v.muted  = muted || !!audioTrack;
      if (a) { a.volume = Math.min(1, volume); a.muted = muted; }
    }
  }, [volume, muted, levelling, audioTrack]);

  useEffect(() => { applyAudio(); }, [applyAudio, activeId]);
  useEffect(() => { localStorage.setItem("cv.volume", String(volume)); }, [volume]);
  useEffect(() => { localStorage.setItem("cv.levelling", levelling ? "1" : "0"); }, [levelling]);

  // Hand the sound over (or take it back) whenever the chosen track changes.
  useEffect(() => {
    const a = audioRef.current;
    if (!audioTrack) { a?.pause(); return; }
    if (a) a.playbackRate = videoRef.current?.playbackRate || 1;
    syncAudio(true);
  }, [audioTrack, syncAudio]);

  const setRate = useCallback((r) => {
    const v = videoRef.current;
    if (v) v.playbackRate = r;
    setRateState(r);
    // Stored here, not off the state: holding for 2× moves the state too, and
    // a hold must not become the speed the next video opens at.
    localStorage.setItem("cv.rate", String(r));
    syncAudio(true);
  }, [syncAudio]);

  const reportProgress = useCallback(async () => {
    const w = watchRef.current;
    const vid = activeIdRef.current;
    if (!vid || w.watched < 1) return;
    if (w.posting && w.sessionId == null) return; // avoid a 2nd session in-flight (StrictMode)
    const el = videoRef.current;
    const sent = w.watched;             // seconds added while this is in flight go out next time
    w.posting = true;
    try {
      const r = await postWatchProgress(vid, {
        session_id:    w.sessionId,
        profile:       profileRef.current,
        watched_secs:  sent,
        position_secs: el ? el.currentTime : 0,
        duration_secs: el && el.duration ? el.duration : null,
      });
      if (r.session_id != null) w.sessionId = r.session_id;
      if (r.profile) profileRef.current = r.profile;
      w.reported  = sent;
      if (r.completed && !w.completed) {
        w.completed = true;
        setCompletedId(vid);
        onCompletedRef.current?.(vid);
      }
    } catch {
      w.reported = sent;                // backend down: retry after the next 15 s, not on every tick
    } finally { w.posting = false; }
  }, []);

  const clearQueue = useCallback(() => {
    queueRef.current = null;
    pendingSeekRef.current = null;
    setQueue(null);
  }, []);

  const stop = useCallback(() => {
    reportProgress();
    videoRef.current?.pause();
    clearQueue();
    setActiveId(null);
    setMode("inline");
    watchRef.current = fresh();
  }, [reportProgress, clearQueue]);

  // A video deleted from the library (App fires "cv:video-deleted") stops
  // playing and leaves the queue; no progress is posted for it.
  useEffect(() => {
    const onDeleted = (e) => {
      const id = e.detail;
      const q  = queueRef.current;
      if (q && q.items.some(i => i.video_id === id)) {
        const cur   = q.items[q.idx];
        const items = q.items.filter(i => i.video_id !== id);
        if (items.length === 0 || cur.video_id === id) clearQueue();
        else {
          const next = { ...q, items, orig: q.orig.filter(i => i.video_id !== id), idx: items.indexOf(cur) };
          queueRef.current = next;
          setQueue(next);
        }
      }
      if (activeIdRef.current === id) {
        watchRef.current = fresh();
        videoRef.current?.pause();
        setActiveId(null);
        setMode("inline");
      }
    };
    window.addEventListener("cv:video-deleted", onDeleted);
    return () => window.removeEventListener("cv:video-deleted", onDeleted);
  }, [clearQueue]);

  // Swap the file without touching the mode. openInline builds on this.
  const loadVideo = useCallback((id, title) => {
    if (activeIdRef.current !== id) {
      if (activeIdRef.current) reportProgress(); // flush previous video
      watchRef.current = fresh();
      setAudioTrack(null);                       // tracks belong to one video
    }
    setActiveId(id);
    if (title != null) setTitle(title);
    setError(false);
  }, [reportProgress]);

  // ---- resume -------------------------------------------------------------
  // A video opened afresh picks up where its last session stopped. The point
  // comes from the backend and the file from the stream, in either order, so
  // whichever lands second makes the jump. Anything that already chose a spot
  // (a segment queue, a ?t= link, the viewer) wins over it.
  const resumeRef = useRef(null);                  // { id, secs } waiting for the file
  const [resumed, setResumed] = useState(null);    // { id, secs } on screen
  const resumeTimerRef = useRef(null);
  const applyResume = useCallback(() => {
    const r  = resumeRef.current;
    const el = videoRef.current;
    if (!r || !el || r.id !== activeIdRef.current || el.readyState < 1) return;
    resumeRef.current = null;
    if (pendingSeekRef.current != null || el.currentTime > 2) return;
    el.currentTime = r.secs;
    setResumed(r);
    clearTimeout(resumeTimerRef.current);
    resumeTimerRef.current = setTimeout(() => setResumed(null), RESUME_NOTE_MS);
  }, []);
  const startOver = useCallback(() => {
    if (videoRef.current) videoRef.current.currentTime = 0;
    setResumed(null);
  }, []);
  useEffect(() => () => clearTimeout(resumeTimerRef.current), []);

  const openInline = useCallback((id, meta = {}) => {
    // A page opening some other video by hand ends the segment queue; the queue
    // moving itself, or the page catching up with the queue, does not.
    const q = queueRef.current;
    if (q && !queueLoadRef.current && q.items[q.idx]?.video_id !== id) clearQueue();
    if (activeIdRef.current !== id) {
      resumeRef.current = null;
      setResumed(null);
      if (meta.resume !== false && !queueRef.current) {   // a queue picks its own spots
        getResumePoint(id).then(r => {
          if (!r.position_secs || activeIdRef.current !== id) return;
          resumeRef.current = { id, secs: r.position_secs };
          applyResume();
        }).catch(() => {});
      }
    }
    loadVideo(id, meta.title);
    setMode("inline");
  }, [loadVideo, clearQueue, applyResume]);

  const onLeavePage = useCallback(() => {
    const el = videoRef.current;
    if (el && !el.paused && !el.ended) setMode("mini"); // still playing → minimize
    else stop();                                         // paused/ended → close
  }, [stop]);

  const setDock      = useCallback((el) => { dockRef.current = el; }, []);
  const setPosterUrl = useCallback((url) => setPoster(url || null), []);

  // Transport for the page: jump to a second and (by default) start playing.
  // Consumers that need the live position subscribe to the element themselves
  // via usePlaybackTime, so nothing here rerenders on every tick.
  const seek = useCallback((secs, { play = true } = {}) => {
    const el = videoRef.current;
    if (!el) return;
    el.currentTime = Math.max(0, secs || 0);
    if (play) el.play().catch(() => {});
  }, []);
  const play  = useCallback(() => { videoRef.current?.play().catch(() => {}); }, []);
  const pause = useCallback(() => { videoRef.current?.pause(); }, []);
  const togglePlay = useCallback(() => {
    const el = videoRef.current;
    if (!el) return;
    if (el.paused) el.play().catch(() => {}); else el.pause();
  }, []);

  // ---- hold for speed -----------------------------------------------------
  // A press on the picture that outlasts HOLD_MS runs it at HOLD_RATE until the
  // press ends, then puts back whatever speed was set. The click that ends the
  // press is swallowed, or letting go would also pause.
  const holdRef = useRef({ timer: null, prev: null, swallow: false });
  function onStageDown(e) {
    tapRef.current.touch = e.pointerType === "touch";
    if (e.button !== 0) return;
    const el = videoRef.current;
    const h = holdRef.current;
    h.swallow = false;
    clearTimeout(h.timer);
    if (!el || el.paused) return;
    h.timer = setTimeout(() => {
      h.prev = el.playbackRate;
      el.playbackRate = HOLD_RATE;
      setHolding(true);
    }, HOLD_MS);
  }
  function endHold() {
    const h = holdRef.current;
    clearTimeout(h.timer);
    if (h.prev == null) return;
    if (videoRef.current) videoRef.current.playbackRate = h.prev;
    h.prev = null;
    h.swallow = true;
    setHolding(false);
  }
  function onStageClick(e) {
    if (holdRef.current.swallow) { holdRef.current.swallow = false; return; }
    if (!tapRef.current.touch) { togglePlay(); return; }
    onStageTap(e);
  }
  function onStageDoubleClick() {
    // Touch double taps are read tap by tap in onStageTap.
    if (!tapRef.current.touch) toggleFullscreen();
  }
  useEffect(() => () => clearTimeout(holdRef.current.timer), []);

  // ---- double tap to seek (touch) -----------------------------------------
  // The phone hides the ±10s buttons, so, as on YouTube, a double tap on the
  // left or right of the picture seeks 10s back or forward, and each further
  // quick tap on that side adds 10s more. A double tap in the middle is
  // fullscreen. A lone tap still plays or pauses, just DOUBLE_TAP_MS later,
  // once it is clear no second tap is coming.
  const tapRef = useRef({ touch: false, at: 0, side: null, timer: null, run: 0 });
  const [tapSeek, setTapSeek] = useState(null);   // { dir, secs, n } for the bubble
  const tapSeekTimer = useRef(null);
  function onStageTap(e) {
    const tap = tapRef.current;
    const box = e.currentTarget.getBoundingClientRect();
    const x = (e.clientX - box.left) / box.width;
    const side = x < 0.35 ? -1 : x > 0.65 ? 1 : 0;
    const now = e.timeStamp;
    const again = now - tap.at < DOUBLE_TAP_MS && tap.side === side;
    tap.at = now;
    tap.side = side;
    if (!again) {
      tap.run = 0;
      clearTimeout(tap.timer);
      tap.timer = setTimeout(() => { tap.timer = null; togglePlay(); }, DOUBLE_TAP_MS);
      return;
    }
    clearTimeout(tap.timer);
    tap.timer = null;
    if (side === 0) { tap.at = 0; toggleFullscreen(); return; }
    const el = videoRef.current;
    if (!el) return;
    tap.run += 1;
    const end = Number.isFinite(el.duration) ? el.duration : Infinity;
    seek(Math.min(end, el.currentTime + side * TAP_SEEK_SECS), { play: !el.paused });
    setTapSeek(t => ({ dir: side, secs: tap.run * TAP_SEEK_SECS, n: (t?.n || 0) + 1 }));
    clearTimeout(tapSeekTimer.current);
    tapSeekTimer.current = setTimeout(() => setTapSeek(null), 700);
  }
  useEffect(() => () => { clearTimeout(tapRef.current.timer); clearTimeout(tapSeekTimer.current); }, []);

  // ---- fullscreen ---------------------------------------------------------
  // The shell goes fullscreen, not the <video>: the controls are ours and sit
  // beside it, and a fullscreen <video> would take the picture and leave them.
  const toggleFullscreen = useCallback(() => {
    const el = shellRef.current;
    if (!el) return;
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else el.requestFullscreen?.().catch(() => {});
  }, []);

  useEffect(() => {
    const onChange = () => {
      const on = !!document.fullscreenElement && document.fullscreenElement === shellRef.current;
      fsRef.current = on;
      setFullscreen(on);
      // Inline placement writes left/top/width/height; fullscreen needs them gone.
      if (on && shellRef.current) {
        const s = shellRef.current.style;
        s.left = s.top = s.width = s.height = "";
      }
    };
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, []);

  // ---- segment queue ------------------------------------------------------
  // Items: { segment_id, video_id, video_title, start_secs, end_secs, title }.
  // Playing one means: make sure its file is loaded, jump to start, and when the
  // playhead reaches end move to the next item, switching files as needed.

  const loadItem = useCallback((q, idx) => {
    const item = q.items[idx];
    if (!item) return;
    advancingRef.current = false;
    const next = { ...q, idx };
    queueRef.current = next;
    setQueue(next);
    const el = videoRef.current;
    if (activeIdRef.current === item.video_id && el) {
      el.currentTime = item.start_secs || 0;
      el.play().catch(() => {});
      return;
    }
    pendingSeekRef.current = item.start_secs || 0;
    queueLoadRef.current = true;
    try {
      loadVideo(item.video_id, item.video_title);
      // On the video page, follow the queue so title and segments match the sound.
      if (modeRef.current === "inline") navigate(`/video/${item.video_id}`);
    } finally {
      // The page's own openInline for this id runs after render; keep the flag
      // up until then so it is read as "catching up", not "user picked another".
      setTimeout(() => { queueLoadRef.current = false; }, 0);
    }
  }, [loadVideo, navigate]);

  const shuffled = (items, keepFirst) => {
    const rest = keepFirst ? items.filter(i => i !== keepFirst) : [...items];
    for (let i = rest.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [rest[i], rest[j]] = [rest[j], rest[i]];
    }
    return keepFirst ? [keepFirst, ...rest] : rest;
  };

  const playQueue = useCallback((items, meta = {}, startIdx = 0, { shuffle = false } = {}) => {
    if (!items || items.length === 0) return;
    const orig  = [...items];
    const first = items[Math.min(startIdx, items.length - 1)];
    const list  = shuffle ? shuffled(orig, first) : orig;
    const q = { items: list, idx: shuffle ? 0 : Math.min(startIdx, items.length - 1), orig, meta, shuffle, loop: false };
    loadItem(q, q.idx);
  }, [loadItem]);

  const queueStep = useCallback((dir) => {
    const q = queueRef.current;
    if (!q) return;
    let idx = q.idx + dir;
    if (idx >= q.items.length) {
      if (!q.loop) { clearQueue(); videoRef.current?.pause(); return; }
      idx = 0;
    }
    if (idx < 0) idx = q.loop ? q.items.length - 1 : 0;
    loadItem(q, idx);
  }, [loadItem, clearQueue]);
  const queueNext = useCallback(() => queueStep(1),  [queueStep]);
  const queuePrev = useCallback(() => queueStep(-1), [queueStep]);

  const toggleShuffle = useCallback(() => {
    const q = queueRef.current;
    if (!q) return;
    const cur = q.items[q.idx];
    const next = q.shuffle
      ? { ...q, shuffle: false, items: q.orig, idx: Math.max(0, q.orig.indexOf(cur)) }
      : { ...q, shuffle: true,  items: shuffled(q.orig, cur), idx: 0 };
    queueRef.current = next;
    setQueue(next);
  }, []);
  const toggleLoop = useCallback(() => {
    const q = queueRef.current;
    if (!q) return;
    const next = { ...q, loop: !q.loop };
    queueRef.current = next;
    setQueue(next);
  }, []);

  // The file under the stream was rewritten (tags written into it): its bytes
  // moved, so fetch it again and carry on from the same spot, playing or not.
  const reloadSource = useCallback((id) => {
    const el = videoRef.current;
    if (!el || activeIdRef.current !== id) return;
    const at = el.currentTime, paused = el.paused;
    const done = new AbortController();
    el.addEventListener("loadedmetadata", () => {
      done.abort();
      if (activeIdRef.current !== id) return;
      el.currentTime = at;
      if (paused) el.pause(); else el.play().catch(() => {});
    }, { signal: done.signal });
    el.addEventListener("error", () => done.abort(), { signal: done.signal });
    setSrcRev(r => r + 1);
  }, []);

  function handleLoadedMetadata(e) {
    const el = e.target;
    if (el.playbackRate !== rate) el.playbackRate = rate;
    applyAudio();
    applyResume();
    if (pendingSeekRef.current == null) return;
    el.currentTime = pendingSeekRef.current;
    pendingSeekRef.current = null;
    el.play().catch(() => {});
    syncAudio(true);
  }
  function queueTick(t) {
    const q = queueRef.current;
    if (!q || advancingRef.current) return;
    const item = q.items[q.idx];
    if (item && item.end_secs != null && t >= item.end_secs - 0.25) {
      advancingRef.current = true;
      queueStep(1);
    }
  }
  function handleEnded() {
    reportProgress();
    audioRef.current?.pause();
    if (queueRef.current && !advancingRef.current) { advancingRef.current = true; queueStep(1); }
  }

  // Clear inline positioning when leaving inline so the .cv-shell-mini CSS takes over.
  useEffect(() => {
    if (mode !== "inline" && shellRef.current) {
      const s = shellRef.current.style;
      s.left = s.top = s.width = s.height = "";
    }
  }, [mode]);

  // Keep the never-unmounted shell overlaying the page dock while inline.
  // The <video> stays in the shell the whole time, so it never pauses on navigation.
  // Only a rect that moved is written: four style writes a frame for a page
  // that sits still cost a style pass every frame for as long as it plays.
  useEffect(() => {
    let raf, last = "";
    const place = () => {
      const shell = shellRef.current;
      const dock  = dockRef.current;
      if (shell && !fsRef.current && activeIdRef.current && modeRef.current === "inline" && dock) {
        const r = dock.getBoundingClientRect();
        const key = `${r.left},${r.top},${r.width},${r.height}`;
        // Compared against the shell's own left too: leaving inline or
        // fullscreen clears the styles, and they must come back.
        if (key !== last || !shell.style.left) {
          last = key;
          shell.style.left   = `${r.left}px`;
          shell.style.top    = `${r.top}px`;
          shell.style.width  = `${r.width}px`;
          shell.style.height = `${r.height}px`;
        }
      }
      raf = requestAnimationFrame(place);
    };
    raf = requestAnimationFrame(place);
    return () => cancelAnimationFrame(raf);
  }, []);

  // Best-effort flush if the tab/window closes (fetch wouldn't finish).
  useEffect(() => {
    const onHide = () => {
      const w = watchRef.current;
      const el = videoRef.current;
      // The first post is still out: a beacon without its session id would start a second session.
      if (activeIdRef.current && w.watched >= 1 && !(w.posting && w.sessionId == null)) {
        watchBeacon(activeIdRef.current, {
          session_id:    w.sessionId,
          profile:       profileRef.current,
          watched_secs:  w.watched,
          position_secs: el ? el.currentTime : 0,
          duration_secs: el && el.duration ? el.duration : null,
        });
      }
    };
    window.addEventListener("pagehide", onHide);
    return () => window.removeEventListener("pagehide", onHide);
  }, []);

  function handleTimeUpdate(e) {
    const w = watchRef.current;
    const t = e.target.currentTime;
    if (e.target.seeking) return;      // a drag fires timeupdate at each new spot before seeked
    if (w.lastTime != null) {
      const delta = t - w.lastTime;
      if (delta > 0 && delta < 2) w.watched += delta; // big jumps are seeks → ignore
    }
    w.lastTime = t;
    if (w.watched - w.reported >= 15) reportProgress();
    syncAudio();
    queueTick(t);
  }
  function handleSeeking() { watchRef.current.lastTime = null; }
  function handleSeeked(e) { watchRef.current.lastTime = e.target.currentTime; syncAudio(true); }
  function handleError() {
    // A queue skips an item whose file won't play (moved, deleted) instead of
    // ending there. Never past the end, so a loop of broken files can't spin.
    const q = queueRef.current;
    if (q && q.idx < q.items.length - 1) { advancingRef.current = true; queueStep(1); return; }
    if (modeRef.current === "mini") stop(); else setError(true);
  }

  // The picture stalls on its own buffer; hold the sound until it is back.
  function handleWaiting() { if (trackRef.current) audioRef.current?.pause(); }
  function handlePlaying() { syncAudio(true); }

  // A track that will not play is worse than no track: fall back to the original.
  function handleAudioError() { setAudioTrack(null); }

  // One object per actual change. Built fresh on every render, it made every
  // consumer (the controls, the video page, the queue bar) rerender whenever
  // the provider did, for nothing.
  const ctx = useMemo(() => ({
    activeId, mode, error, completedId, title,
    openInline, onLeavePage, close: stop, setDock, setPoster: setPosterUrl,
    videoRef, seek, play, pause, togglePlay,
    queue, playQueue, queueNext, queuePrev, toggleShuffle, toggleLoop, clearQueue,
    audioTrack, selectAudioTrack,
    audioTracks: audioTracks.id === activeId ? audioTracks.list : NONE,
    setAudioTracks: publishAudioTracks,
    segments: segments.id === activeId ? segments.list : NONE,
    setSegments: publishSegments,
    chapters: chapters.id === activeId ? chapters.list : NONE,
    setChapters: publishChapters,
    volume, setVolume, muted, setMuted, levelling, setLevelling,
    rate, setRate, fullscreen, toggleFullscreen, reloadSource,
  }), [
    activeId, mode, error, completedId, title,
    openInline, onLeavePage, stop, setDock, setPosterUrl,
    seek, play, pause, togglePlay,
    queue, playQueue, queueNext, queuePrev, toggleShuffle, toggleLoop, clearQueue,
    audioTrack, selectAudioTrack, audioTracks, publishAudioTracks, segments, publishSegments,
    chapters, publishChapters,
    volume, setVolume, muted, levelling, setLevelling,
    rate, setRate, fullscreen, toggleFullscreen, reloadSource,
  ]);

  return (
    <PlayerCtx.Provider value={ctx}>
      {children}

      {activeId && (
        <div ref={shellRef} className={`cv-shell cv-shell-${mode}${fullscreen ? " cv-shell-fs" : ""}`}>
          {mode === "mini" && (
            <div className="cv-mini-bar" key="bar">
              <button className="cv-mini-btn" title="Expand" onClick={() => navigate(`/video/${activeId}`)}><Icon name="expand" size={14} /></button>
              <span className="cv-mini-title">{title}</span>
              <button className="cv-mini-btn" title="Close" onClick={stop}><Icon name="close" size={14} /></button>
            </div>
          )}
          {mode === "mini" && queue && <QueueBar compact />}
          <div
            className="cv-stage"
            onClick={onStageClick}
            onDoubleClick={onStageDoubleClick}
            onPointerDown={onStageDown}
            onPointerUp={endHold}
            onPointerCancel={endHold}
            onPointerLeave={endHold}
            // A long press on touch would open the context menu over the speed-up.
            onContextMenu={e => { if (holding) e.preventDefault(); }}
          >
            {tapSeek && (
              <div key={tapSeek.n} className={`cv-tap-seek ${tapSeek.dir < 0 ? "is-back" : "is-fwd"}`} aria-hidden="true">
                <Icon name={tapSeek.dir < 0 ? "back10" : "fwd10"} size={22} />
                {tapSeek.dir < 0 ? "−" : "+"}{tapSeek.secs}s
              </div>
            )}
            {holding && (
              <div className="cv-hold-badge">
                {HOLD_RATE}× <Icon name="skipFwd" size={13} />
              </div>
            )}
            <video
              key="cv-video"
              ref={setVideoEl}
              className="cv-video"
              playsInline
              preload="metadata"
              poster={poster || thumbUrl(activeId)}
              src={srcRev ? `${streamUrl(activeId)}?r=${srcRev}` : streamUrl(activeId)}
              onError={handleError}
              onPlay={() => { setError(false); gestureRef.current = true; applyAudio(); syncAudio(true); }}
              onTimeUpdate={handleTimeUpdate}
              onSeeking={handleSeeking}
              onSeeked={handleSeeked}
              onLoadedMetadata={handleLoadedMetadata}
              onPause={() => { reportProgress(); audioRef.current?.pause(); }}
              onEnded={handleEnded}
              onWaiting={handleWaiting}
              onPlaying={handlePlaying}
              onRateChange={e => { setRateState(e.target.playbackRate); syncAudio(true); }}
            />
          </div>
          {resumed && resumed.id === activeId && mode !== "mini" && (
            <div className="cv-resume">
              <span className="cv-resume-label">Resumed at</span> <b>{fmtTime(resumed.secs)}</b>
              <button className="cv-resume-btn" onClick={startOver}>Start over</button>
              <button className="cv-resume-x" onClick={() => setResumed(null)} title="Dismiss">
                <Icon name="close" size={12} />
              </button>
            </div>
          )}
          <PlayerControls compact={mode === "mini"} />
          {audioTrack && (
            <audio
              key={`cv-audio-${audioTrack.id}`}
              ref={setAudioEl}
              preload="auto"
              src={audioTrackUrl(audioTrack.id)}
              onLoadedMetadata={() => { applyAudio(); syncAudio(true); }}
              onError={handleAudioError}
            />
          )}
        </div>
      )}
    </PlayerCtx.Provider>
  );
}
