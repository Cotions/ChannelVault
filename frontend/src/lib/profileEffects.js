// Profile effect preferences and custom effects: decorative overlays on the
// creator profile panel. Synced with the backend (/profile-effects) with
// localStorage as an instant local cache.
import { useSyncExternalStore } from "react";
import { BUILTIN_BACKGROUNDS, BUILTIN_EFFECTS, DEFAULT_BACKGROUND } from "./effectBuiltins";
import {
  getProfileEffects, patchProfileEffects,
  saveCustomProfileEffect, deleteCustomProfileEffect,
  saveCustomBackgroundApi, deleteCustomBackgroundApi,
} from "./api";

const KEY = "cv:profile-effects";
const EVENT = "cv:profile-effects";

export const DEFAULT_EFFECT = "celestial";

const EMPTY = {
  enabled: true,
  fallback: DEFAULT_EFFECT,
  artists: {},
  custom: [],
  background: DEFAULT_BACKGROUND,
  custom_backgrounds: [],
};
let cache = null;
let synced = false;

function normalize(raw) {
  if (!raw || typeof raw !== "object") return EMPTY;
  return {
    enabled: raw.enabled !== false,
    fallback: typeof raw.fallback === "string" && raw.fallback ? raw.fallback : DEFAULT_EFFECT,
    artists: raw.artists && typeof raw.artists === "object" ? { ...raw.artists } : {},
    custom: Array.isArray(raw.custom) ? raw.custom : [],
    background: typeof raw.background === "string" && raw.background ? raw.background : DEFAULT_BACKGROUND,
    custom_backgrounds: Array.isArray(raw.custom_backgrounds) ? raw.custom_backgrounds : [],
  };
}

function read() {
  if (cache) return cache;
  try {
    cache = normalize(JSON.parse(localStorage.getItem(KEY) || "{}"));
  } catch {
    cache = EMPTY;
  }
  return cache;
}

function writeLocal(next) {
  const normalized = normalize(next);
  const serialized = JSON.stringify(normalized);
  if (cache && JSON.stringify(cache) === serialized) return;
  cache = normalized;
  try { localStorage.setItem(KEY, serialized); } catch {}
  window.dispatchEvent(new Event(EVENT));
}

export async function refreshProfileEffects() {
  try {
    const data = await getProfileEffects();
    if (data && typeof data === "object") writeLocal(data);
  } catch {
    /* backend offline: keep local cache */
  }
  return read();
}

function ensureSynced() {
  if (synced) return;
  synced = true;
  refreshProfileEffects();
  window.addEventListener("focus", () => refreshProfileEffects());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshProfileEffects();
  });
}

function subscribe(fn) {
  ensureSynced();
  const onStorage = e => { if (e.key === KEY) { cache = null; fn(); } };
  window.addEventListener(EVENT, fn);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(EVENT, fn);
    window.removeEventListener("storage", onStorage);
  };
}

export function useEffectPrefs() {
  return useSyncExternalStore(subscribe, read);
}

export function getAllEffects(prefs = read()) {
  return [...BUILTIN_EFFECTS, ...(prefs.custom || [])];
}

export function getEffectById(id, prefs = read()) {
  if (!id || id === "none") return null;
  return getAllEffects(prefs).find(e => e.id === id) || null;
}

function pushPrefs(patch) {
  patchProfileEffects(patch)
    .then(d => { if (d?.state) writeLocal(d.state); })
    .catch(() => {});
}

export function setEffectsEnabled(enabled) {
  writeLocal({ ...read(), enabled });
  pushPrefs({ enabled });
}

export function setFallbackEffect(id) {
  writeLocal({ ...read(), fallback: id });
  pushPrefs({ fallback: id });
}

export function setArtistEffect(artist, id) {
  const artists = { ...read().artists };
  if (id == null) delete artists[artist];
  else artists[artist] = id;
  writeLocal({ ...read(), artists });
  pushPrefs({ artist, effect: id });
}

export async function saveCustomEffect(effect) {
  const cur = read();
  const optimistic = {
    id: effect.id || `custom-${Date.now().toString(36)}`,
    name: (effect.name || "Untitled effect").trim().slice(0, 40),
    hint: (effect.hint || "").trim().slice(0, 120),
    html: effect.html || "",
    css: effect.css || "",
    js: effect.js || "",
    custom: true,
  };
  const exists = cur.custom.some(e => e.id === optimistic.id);
  const custom = exists
    ? cur.custom.map(e => (e.id === optimistic.id ? optimistic : e))
    : [...cur.custom, optimistic];
  writeLocal({ ...cur, custom });

  try {
    const data = await saveCustomProfileEffect(optimistic);
    if (data?.state) writeLocal(data.state);
    return data?.effect || optimistic;
  } catch {
    return optimistic;
  }
}

export async function deleteCustomEffect(id) {
  const cur = read();
  const custom = cur.custom.filter(e => e.id !== id);
  const artists = { ...cur.artists };
  for (const [k, v] of Object.entries(artists)) {
    if (v === id) delete artists[k];
  }
  const fallback = cur.fallback === id ? DEFAULT_EFFECT : cur.fallback;
  writeLocal({ ...cur, custom, artists, fallback });

  try {
    const data = await deleteCustomProfileEffect(id);
    if (data?.state) writeLocal(data.state);
  } catch {
    /* keep local deletion */
  }
}

// The effect id to draw for an artist, or null for nothing.
export function resolveEffect(prefs, artist) {
  if (!prefs.enabled) return null;
  const id = prefs.artists[artist] ?? prefs.fallback;
  return id === "none" ? null : id;
}

// --- Full-app backgrounds ---

export function getAllBackgrounds(prefs = read()) {
  return [...BUILTIN_BACKGROUNDS, ...(prefs.custom_backgrounds || [])];
}

export function getBackgroundById(id, prefs = read()) {
  if (!id || id === "none") return null;
  return getAllBackgrounds(prefs).find(b => b.id === id) || null;
}

export function setActiveBackground(id) {
  const next = id || DEFAULT_BACKGROUND;
  writeLocal({ ...read(), background: next });
  pushPrefs({ background: next });
}

export async function saveCustomBackground(bg, { activate = false } = {}) {
  const cur = read();
  const optimistic = {
    id: bg.id || `custom-bg-${Date.now().toString(36)}`,
    name: (bg.name || "Untitled background").trim().slice(0, 40),
    hint: (bg.hint || "").trim().slice(0, 120),
    html: bg.html || "",
    css: bg.css || "",
    js: bg.js || "",
    custom: true,
  };
  const list = cur.custom_backgrounds || [];
  const exists = list.some(b => b.id === optimistic.id);
  const custom_backgrounds = exists
    ? list.map(b => (b.id === optimistic.id ? optimistic : b))
    : [...list, optimistic];
  writeLocal({ ...cur, custom_backgrounds, ...(activate ? { background: optimistic.id } : {}) });

  try {
    const data = await saveCustomBackgroundApi({ ...optimistic, activate });
    if (data?.state) writeLocal(data.state);
    return data?.background || optimistic;
  } catch {
    return optimistic;
  }
}

export async function deleteCustomBackground(id) {
  const cur = read();
  const custom_backgrounds = (cur.custom_backgrounds || []).filter(b => b.id !== id);
  const background = cur.background === id ? DEFAULT_BACKGROUND : cur.background;
  writeLocal({ ...cur, custom_backgrounds, background });

  try {
    const data = await deleteCustomBackgroundApi(id);
    if (data?.state) writeLocal(data.state);
  } catch {
    /* keep local deletion */
  }
}
