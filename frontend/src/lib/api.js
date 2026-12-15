// Dev server runs on a different port, so it needs the absolute backend URL.
// A production build is served by the backend itself, so same-origin is correct
// and the app keeps working on any port.
const BASE = import.meta.env.DEV ? "http://localhost:3360" : "";

// The backend refuses any API request that lacks this header, GET included. A
// hostile page in another tab cannot add a custom header without a CORS
// preflight, which the backend never grants, nor through an <img> or <iframe>.
// Same-origin fetch adds it freely. Media URLs (thumbs, stream, export) are the
// exception: they load via src/href and the backend exempts them.
const CSRF_HEADERS = { "X-ChannelVault": "1" };

// The library this page was loaded in. Sent with every request; the backend
// refuses a write from a tab left open across a profile switch (409), and the
// tab reloads into the library that is active now.
function setPageProfile(id) {
  if (id) CSRF_HEADERS["X-ChannelVault-Profile"] = id;
}
async function json(r) {
  if (r.status === 409) {
    const body = await r.clone().json().catch(() => null);
    if (body?.profile_switched) window.location.assign("/");
  }
  return r.json();
}

async function get(path) {
  const r = await fetch(`${BASE}${path}`, { headers: CSRF_HEADERS });
  if (!r.ok) {
    const e = new Error(`GET ${path} → ${r.status}`);
    e.status = r.status;              // pages tell "gone" (404) from "failed"
    e.detail = (await r.json().catch(() => null))?.error;   // the backend's reason, when it gave one
    throw e;
  }
  return r.json();
}

async function post(path, body) {
  const r = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...CSRF_HEADERS },
    body: JSON.stringify(body),
  });
  return json(r);
}

async function patch(path, body) {
  const r = await fetch(`${BASE}${path}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json", ...CSRF_HEADERS },
    body: JSON.stringify(body),
  });
  return json(r);
}

async function del(path) {
  const r = await fetch(`${BASE}${path}`, { method: "DELETE", headers: CSRF_HEADERS });
  return json(r);
}

export async function getConfig() {
  const c = await get("/config");
  setPageProfile(c.active_profile);
  return c;
}
export function saveConfig(dir)      { return post("/config", { watch_directory: dir }); }
export function saveDataDir(dir)     { return post("/config", { data_directory: dir }); }
export function saveMediaRoots(roots) { return post("/config", { media_roots: roots }); }
export function saveYtdlp(opts)      { return post("/config", opts); }
export function getYtdlpStatus()     { return get("/ytdlp/status"); }
export function getProfiles()        { return get("/profiles"); }
export function createProfile(p)     { return post("/profiles", p); }
export function renameProfile(id, name) { return patch(`/profiles/${encodeURIComponent(id)}`, { name }); }
export function deleteProfile(id)    { return del(`/profiles/${encodeURIComponent(id)}`); }
export function activateProfile(id)  { return post(`/profiles/${encodeURIComponent(id)}/activate`, {}); }
export function browse()             { return get("/browse"); }
export function browseData()         { return get("/browse?title=Select+data+directory"); }
export function browseFile()         { return get("/browse-file"); }
export function readFileTags(path)   { return post("/read-file-tags", { file_path: path }); }
// The library list comes without descriptions (half its bytes): one video
// alone carries its own, and search asks the backend which descriptions match.
export function getVideos()        { return get("/videos"); }
export function getVideo(id)       { return get(`/videos/${id}`); }
export function searchDescriptions(q, signal) {
  return fetch(`${BASE}/search/descriptions?q=${encodeURIComponent(q)}`, { headers: CSRF_HEADERS, signal })
    .then(r => (r.ok ? r.json() : { ids: [] }));
}
export function getWanted()        { return get("/wanted"); }
export function getIgnored()       { return get("/ignored"); }
export function deleteVideo(id)    { return del(`/videos/${id}`); }
export function addVideoManual(data) { return post("/videos/manual", data); }
export function fetchMetadata(id)    { return post(`/fetch-metadata/${id}`, {}); }
export function writeTags(id, body)  { return post(`/videos/${id}/write-tags`, body); }
export function removeMark(id)     { return del(`/mark/${id}`); }
export function getDuplicates()    { return get("/data-quality/duplicates"); }
export function getMissing()       { return get("/data-quality/missing"); }
export function getQualityChecks() { return get("/data-quality/checks"); }
export function organizePreview(source) {
  return get(`/organize/preview${source ? `?source=${encodeURIComponent(source)}` : ""}`);
}
export function organizeApply({ files, source, mode } = {}) {
  return post("/organize/apply", { files, source, mode });
}
export function importInspect(file)   { return get(`/import/inspect?file=${encodeURIComponent(file)}`); }
export function importThumbUrl(file)  { return `${BASE}/import/thumb?file=${encodeURIComponent(file)}`; }
export function importFetchMeta(file, videoId) { return post("/import/fetch-meta", { file, video_id: videoId }); }
export function importEnrich(file, fields) { return post("/import/enrich", { file, fields }); }
// size: "card" or "avatar" asks the backend for a scaled-down copy, a
// fraction of the full-size file; left out, the original (player poster).
const sized = size => (size ? `?size=${size}` : "");
export function thumbUrl(id, size)       { return `${BASE}/thumb/${id}${sized(size)}`; }
export function latestThumbUrl(id, size) { return `${BASE}/thumb-latest/${id}${sized(size)}`; }
export function streamUrl(id)      { return `${BASE}/stream/${id}`; }
export function getPlaylists()           { return get("/playlists"); }
export function createPlaylist(name)     { return post("/playlists", { name }); }
export function deletePlaylist(id)       { return del(`/playlists/${id}`); }
export function getPlaylist(id)          { return get(`/playlists/${id}`); }
export function addToPlaylist(id, videoId)      { return post(`/playlists/${id}/videos`, { video_id: videoId }); }
export function removeFromPlaylist(id, videoId) { return del(`/playlists/${id}/videos/${videoId}`); }
export function getResumePoint(id)  { return get(`/videos/${id}/resume`); }
export function postWatchProgress(id, data) { return post(`/watch-progress/${id}`, data); }
export function watchBeacon(id, data) {
  // sendBeacon cannot carry the CSRF header, so use a keepalive fetch: it also
  // survives page unload and lets us attach headers.
  try {
    fetch(`${BASE}/watch-progress/${id}`, {
      method: "POST",
      keepalive: true,
      headers: { "Content-Type": "application/json", ...CSRF_HEADERS },
      body: JSON.stringify(data),
    }).catch(() => {});
    return true;
  } catch { return false; }
}
export function getWatchHistory()  { return get("/watch-history"); }
export function exportCsvUrl()     { return `${BASE}/export/csv`; }
export function exportJsonUrl()    { return `${BASE}/export/json`; }
// A chosen picture keeps its URL, so the version saved this session rides
// along: every <img> showing the artist reloads instead of keeping the old one.
const avatarVersions = Object.create(null);
export function artistThumbUrl(name, size = "avatar") {
  const q = new URLSearchParams();
  if (avatarVersions[name]) q.set("v", avatarVersions[name]);
  if (size) q.set("size", size);
  const qs = q.toString();
  return `${BASE}/artist-thumb/${encodeURIComponent(name)}${qs ? `?${qs}` : ""}`;
}
export function getArtistAvatars()   { return get("/artist-avatars"); }
export function artistAvatarSrcUrl(token) { return `${BASE}/artist-avatar-src/${encodeURIComponent(token)}`; }
export function uploadArtistAvatar(dataUrl) { return post("/artist-avatar/upload", { data: dataUrl }); }
export async function setArtistAvatar(choice) {
  const r = await post("/artist-avatar", choice);
  if (r?.ok) avatarVersions[choice.name] = r.v;
  return r;
}
export async function clearArtistAvatar(name) {
  const r = await del(`/artist-avatar/${encodeURIComponent(name)}`);
  if (r?.ok) avatarVersions[name] = `d${Date.now().toString(36)}`;
  return r;
}
export function getThumbnails(id)    { return get(`/thumbnails/${id}`); }
export function fetchThumbnail(id, force = false) { return post(`/fetch-thumbnail/${id}`, force ? { force: true } : {}); }
export function thumbnailVersionUrl(id, file) { return `${BASE}/thumbnail-version/${id}/${file}`; }
export function getCreators()      { return get("/creators"); }
export async function getCreator(name) {
  try { return await get(`/creator/${encodeURIComponent(name)}`); }
  catch { return null; }
}
export function getArtistUploads(name) { return get(`/artist-uploads/${encodeURIComponent(name)}`); }
export function getArtistLinks(name) { return get(`/artist-links/${encodeURIComponent(name)}`); }
export function linkArtists(a, b)    { return post("/artist-links", { a, b }); }
export function unlinkArtist(name)   { return del(`/artist-links/${encodeURIComponent(name)}`); }
export function getFeed()            { return get("/feed"); }
export function getFeedCount()       { return get("/feed/count"); }
export function checkFeed()          { return post("/feed/check", {}); }
export function dismissFeedItem(video_id, dismissed = true) { return post("/feed/dismiss", { video_id, dismissed }); }
export function saveFeedSettings(opts) { return post("/config", opts); }
export function getChannelIds()      { return get("/channel-ids"); }
export function setChannelId(name, channelId) { return post("/channel-ids", { channel_name: name, channel_id: channelId }); }
export function markWanted(v)  { return post("/want-to-download", v); }
export function markIgnored(v) { return post("/do-not-want", v); }
export function getArtistNameInfo(name) { return get(`/artist-name/${encodeURIComponent(name)}`); }
export function renameArtist(from, to, dryRun = false) { return post("/artist-rename", { from, to, dry_run: dryRun }); }
export function keepArtistName(name) { return post("/artist-rename/keep", { name }); }
export function getChannelStatuses()  { return get("/channel-status"); }
export function setChannelStatus(name, status) { return post("/channel-status", { channel_name: name, status }); }
export function getArtistRatings()    { return get("/artist-ratings"); }
export function setArtistRating(name, rating) { return post("/artist-ratings", { channel_name: name, rating }); }
export function saveRatingSettings(rating) { return post("/config", { rating }); }

// Tags and segments
export function getTags()                    { return get("/tags"); }
export function createTag(name, color)       { return post("/tags", color ? { name, color } : { name }); }
export function updateTag(id, fields)        { return patch(`/tags/${id}`, fields); }
export function deleteTag(id)                { return del(`/tags/${id}`); }
export function getTagVideos(id)             { return get(`/tags/${id}/videos`); }
export function getTagSegments(id)           { return get(`/tags/${id}/segments`); }
export function addTagRule(id, keyword)      { return post(`/tags/${id}/rules`, { keyword }); }
export function deleteTagRule(id, ruleId)    { return del(`/tags/${id}/rules/${ruleId}`); }
export function applyTagRules()              { return post("/tags/apply-rules", {}); }
export function getSegments(videoId)         { return get(`/videos/${videoId}/segments`); }
export function createSegment(videoId, data) { return post(`/videos/${videoId}/segments`, data); }
export function updateSegment(id, fields)    { return patch(`/segments/${id}`, fields); }
export function deleteSegment(id)            { return del(`/segments/${id}`); }
export function addSegmentTag(id, name)      { return post(`/segments/${id}/tags`, { name }); }
export function removeSegmentTag(id, tagId)  { return del(`/segments/${id}/tags/${tagId}`); }
export function addVideoTag(videoId, name)   { return post(`/videos/${videoId}/tags`, { name }); }
export function removeVideoTag(videoId, tagId) { return del(`/videos/${videoId}/tags/${tagId}`); }
// Read-only chapters (the file's, or a 0:00 list in the description) for the player.
export function getChapters(videoId)         { return get(`/chapters/${videoId}`); }

// Alternate audio tracks
export function getAudioTracks(videoId, { suggest = true } = {}) {
  return get(`/videos/${videoId}/audio-tracks${suggest ? "" : "?suggest=0"}`);
}
export function addAudioTrack(videoId, data) { return post(`/videos/${videoId}/audio-tracks`, data); }
export function updateAudioTrack(id, fields) { return patch(`/audio-tracks/${id}`, fields); }
export function deleteAudioTrack(id)         { return del(`/audio-tracks/${id}`); }
export function audioTrackUrl(id)            { return `${BASE}/audio-track/${id}`; }
export function browseAudioFile()            { return get("/browse-file?kind=audio&title=Select+audio+file"); }

export function shutdownApp()      { return post("/shutdown", {}); }

export function scan(onEvent, artist) {
  return stream(artist ? `/scan?artist=${encodeURIComponent(artist)}` : "/scan", onEvent);
}

// Server-sent progress: POST, then hand each `data:` JSON line to onEvent.
export async function stream(path, onEvent) {
  const r = await fetch(`${BASE}${path}`, { method: "POST", headers: CSRF_HEADERS });
  if (!r.ok) {
    if (r.status === 409) await json(r);   // stale tab: reloads into the active library
    throw new Error(`${path} failed`);
  }
  const reader  = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    const lines = buf.split("\n\n");
    buf = lines.pop();
    for (const chunk of lines) {
      const line = chunk.trim();
      if (!line.startsWith("data:")) continue;
      try { onEvent(JSON.parse(line.slice(5).trim())); } catch {}
    }
  }
}
export function getDownloads()       { return get("/downloads"); }
export function addDownload(v)       { return post("/downloads", v); }
export function cancelDownload(id)   { return post(`/downloads/${id}/cancel`, {}); }
export function retryDownload(id)    { return post(`/downloads/${id}/retry`, {}); }
export function removeDownload(id)   { return post(`/downloads/${id}/remove`, {}); }
export function clearDownloads()     { return post("/downloads/clear", {}); }
export function pauseDownloads(paused, now = true) { return post("/downloads/pause", { paused, now }); }
export function getDownloadFormats(id) { return get(`/downloads/formats/${encodeURIComponent(id)}`); }
export function getDownloadPrefs()   { return get("/download-prefs"); }
export function setDownloadPref(p)   { return post("/download-prefs", p); }
export function getProfileEffects()  { return get("/profile-effects"); }
export function patchProfileEffects(p) { return patch("/profile-effects", p); }
export function saveCustomProfileEffect(e) { return post("/profile-effects/custom", e); }
export function deleteCustomProfileEffect(id) { return del(`/profile-effects/custom/${encodeURIComponent(id)}`); }
export function saveCustomBackgroundApi(b) { return post("/profile-effects/backgrounds", b); }
export function deleteCustomBackgroundApi(id) { return del(`/profile-effects/backgrounds/${encodeURIComponent(id)}`); }
