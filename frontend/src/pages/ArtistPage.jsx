import { useState, useEffect, useMemo } from "react";
import { useParams, useNavigate, useSearchParams, Link } from "react-router-dom";
import { goBack } from "../lib/nav";
import { readLayout, saveLayout } from "../lib/layout";
import { sortVideos, videoMatches } from "../lib/sort";
import { useDescriptionHits } from "../lib/descSearch";
import { useSortPins } from "../lib/sortPins";
import { artistsOf } from "../lib/artists";
import { useRememberedPage, useRememberedState } from "../lib/usePagination";
import { getCreator, getCreators, getArtistLinks, linkArtists, unlinkArtist, getChannelStatuses, setChannelStatus, getArtistRatings, setArtistRating, artistThumbUrl, scan } from "../lib/api";
import { ratingsOn } from "../lib/rating";
import { RatingInput } from "../components/Rating";
import { CHANNEL_STATUS, markedOn } from "../lib/channelStatus";
import { describeLink } from "../lib/socials";
import { fmt, safeUrl } from "../lib/fmt";
import { isYouTube } from "../lib/source";
import SortControls from "../components/SortControls";
import Pagination, { PAGE_SIZE } from "../components/Pagination";
import VideoCard from "../components/VideoCard";
import Icon from "../components/Icon";
import DownloadButton from "../components/DownloadButton";
import MarkRow from "../components/MarkRow";
import { useDownloads, prefFor, savePref, QUALITIES, qualityLabel } from "../lib/downloads";
import ChannelLinker from "../components/ChannelLinker";
import SocialIcon from "../components/SocialIcon";
import Menu from "../components/Menu";
import FeedFollow from "../components/FeedFollow";
import ArtistRename from "../components/ArtistRename";
import AvatarPicker from "../components/AvatarPicker";
import ProfileEffect from "../components/ProfileEffect";
import ProfileEffectMenu from "../components/ProfileEffectMenu";
import { useEffectPrefs, resolveEffect } from "../lib/profileEffects";

// Remount per name: the previous one's data, errors and in-flight requests
// must never show on the next.
export default function ArtistPage(props) {
  const { name } = useParams();
  return <ArtistPageBody key={name} {...props} />;
}

function ArtistPageBody({ videos, wanted, ignored, query, rating: ratingSettings, onDelete, onRemoveMark, onEdit, onFetchMeta, playlists, onAddToPlaylist, onScanDone }) {
  const { name } = useParams();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const artist   = name;              // the router already decoded it; again would choke on "%"
  const [layout, setLayout] = useState(readLayout);
  const [sort,   setSort]   = useRememberedState(`artist:${name}:sort`, "upload");
  const [dir,    setDir]    = useRememberedState(`artist:${name}:dir`, "desc");
  const [creator, setCreator] = useState(null);
  // The description shows two lines until clicked; opening it holds for this artist only.
  const [descOpenFor, setDescOpenFor] = useState(null);
  const [scanMsg, setScanMsg] = useState(null);   // null = idle
  const dl = useDownloads();
  const dlPref = prefFor(dl.prefs, artist);
  const [scanning, setScanning] = useState(false);

  const [linked, setLinked] = useState([]);
  const [linking, setLinking] = useState(false);
  const [creatorNames, setCreatorNames] = useState([]);
  const [channelMark, setChannelMark] = useState(null);   // { status, marked_at } or null
  const [rating, setRating] = useState(null);             // 1 to 10 (half stars), null = not rated
  const [ratingBusy, setRatingBusy] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [pickingPicture, setPickingPicture] = useState(false);
  const [, setPictureTick] = useState(0);   // re-render so every avatar picks up the new picture
  const effectPrefs = useEffectPrefs();
  const effect = resolveEffect(effectPrefs, artist);

  async function handleStatus(status) {
    const prev = channelMark;
    setChannelMark(status ? { status, marked_at: new Date().toISOString() } : null);
    try {
      const r = await setChannelStatus(artist, status);
      if (!r.ok) setChannelMark(prev);
    } catch { setChannelMark(prev); }
  }

  // Saved at once; put back if the backend says no.
  async function handleRate(next) {
    const prev = rating;
    setRating(next);
    setRatingBusy(true);
    try {
      const r = await setArtistRating(artist, next);
      if (!r.ok) setRating(prev);
    } catch { setRating(prev); }
    setRatingBusy(false);
  }

  useEffect(() => {
    let alive = true;
    getArtistRatings().then(m => { if (alive) setRating(m?.[artist] || null); }).catch(() => {});
    getCreator(artist).then(c => { if (alive) setCreator(c); }).catch(() => {});
    getArtistLinks(artist).then(l => { if (alive) setLinked(l || []); }).catch(() => {});
    getChannelStatuses().then(m => { if (alive) setChannelMark(m?.[artist] || null); }).catch(() => {});
    return () => { alive = false; };
  }, [artist]);

  // Saved-profile channels count too: a channel can be linked before any of
  // its videos are in the vault.
  useEffect(() => {
    if (!linking) return;
    getCreators().then(c => setCreatorNames((c || []).map(x => x.channel_name))).catch(() => {});
  }, [linking]);

  const allNames = useMemo(() => {
    const set = new Set(creatorNames);
    for (const list of [videos, wanted, ignored]) for (const v of list) for (const a of artistsOf(v)) set.add(a);
    return [...set].sort((a, b) => a.localeCompare(b));
  }, [videos, wanted, ignored, creatorNames]);
  const linkExclude = useMemo(() => new Set([artist, ...linked]), [artist, linked]);

  async function handleLink(other) {
    setLinking(false);
    try {
      const r = await linkArtists(artist, other);
      if (r.ok !== false) setLinked(r.linked || []);
    } catch { /* leave the list as it was */ }
  }

  async function handleUnlink(other) {
    if (!window.confirm(`Unlink ${other} from ${artist}?`)) return;
    try {
      await unlinkArtist(other);
      setLinked(await getArtistLinks(artist));
    } catch { /* leave the list as it was */ }
  }

  // Rescan only this artist's folders instead of the whole library.
  async function handleScan() {
    setScanning(true);
    setScanMsg("Scanning…");
    try {
      await scan(evt => {
        if (evt.type === "start")    setScanMsg(evt.total ? `Scanning 0/${evt.total}…` : "No files found");
        if (evt.type === "progress") setScanMsg(`Scanning ${evt.done}/${evt.total}…`);
        if (evt.type === "done") {
          setScanMsg(evt.total ? `${evt.total} file${evt.total !== 1 ? "s" : ""} scanned${evt.errors ? `, ${evt.errors} error${evt.errors !== 1 ? "s" : ""}` : ""}` : "No files found");
          onScanDone?.();
        }
      }, artist);
    } catch {
      setScanMsg("Scan failed");
    }
    setScanning(false);
    setTimeout(() => setScanMsg(null), 4000);
  }

  function switchLayout(next) {
    setLayout(next);
    saveLayout(next);
  }

  const q = (query || "").trim();
  const pins = useSortPins();   // videos fetched seconds ago hold their slot
  const descHits = useDescriptionHits(q);
  const [page, setPage] = useRememberedPage(`artist:${artist}`, [q, sort, dir]);
  // Memoized: the page re-renders on every download poll and keystroke, and
  // each pass otherwise filters and sorts the whole library again.
  const artistVideos  = useMemo(() => sortVideos(
    videos.filter(v => artistsOf(v).includes(artist) && videoMatches(v, q, descHits)),
    sort, dir, pins
  ), [videos, artist, q, descHits, sort, dir, pins]);

  const pageCount = Math.max(1, Math.ceil(artistVideos.length / PAGE_SIZE));
  const safePage = Math.min(page, pageCount);
  const pageVideos = artistVideos.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE);
  const artistWanted  = useMemo(() => wanted.filter(v => artistsOf(v).includes(artist)), [wanted, artist]);
  const artistIgnored = useMemo(() => ignored.filter(v => artistsOf(v).includes(artist)), [ignored, artist]);
  // A YouTube channel even with nothing downloaded yet: wanted or skipped
  // entries are enough to follow it (the userscript can already have).
  const onYouTube = [...artistVideos, ...artistWanted, ...artistIgnored].some(isYouTube);

  // Videos / Wanted / Ignored (still "skipped" in the URL, so old links work). In the URL so Back and a refresh keep the tab;
  // a tab with nothing left in it falls back to the first that has something.
  const counts = { videos: artistVideos.length, wanted: artistWanted.length, skipped: artistIgnored.length };
  const asked  = params.get("tab");
  // No tab asked for: the first one with something in it.
  const first  = ["videos", "wanted", "skipped"].find(k => counts[k]) || "videos";
  const tab    = counts[asked] ? asked : first;
  function openTab(next) {
    setParams(p => {
      const n = new URLSearchParams(p);
      if (next === "videos") n.delete("tab"); else n.set("tab", next);
      return n;
    }, { replace: true });
  }
  const showTabs = counts.wanted > 0 || counts.skipped > 0;

  const descOpen = descOpenFor === artist;
  const setDescOpen = f => setDescOpenFor(f(descOpen) ? artist : null);
  // The channel's numbers as one line under the handle.
  const profileFacts = creator ? [
    creator.subscriber_count != null && { num: fmt(creator.subscriber_count), label: "subscribers" },
    creator.video_count != null      && { num: fmt(creator.video_count),      label: "videos on YouTube" },
    creator.total_views != null      && { num: fmt(creator.total_views),      label: "views" },
    creator.country                  && { label: creator.country },
    creator.joined_date              && { label: `Joined ${creator.joined_date}` },
  ].filter(Boolean) : [];

  return (
    <div className="card">
      <div className="artist-page-header">
        <button className="btn-secondary btn-back" onClick={() => goBack(navigate)}>
          <Icon name="back" size={15} />Back
        </button>
        <h2 className="artist-page-title">
          {artist}
          {channelMark && CHANNEL_STATUS[channelMark.status] && (
            <span
              className={`channel-status-badge is-${channelMark.status}`}
              title={markedOn(channelMark.marked_at) ? `Marked ${markedOn(channelMark.marked_at)}` : undefined}
            >
              {CHANNEL_STATUS[channelMark.status].label}
            </span>
          )}
          {ratingsOn(ratingSettings) && (
            <RatingInput value={rating} busy={ratingBusy} onChange={handleRate} size={18} />
          )}
        </h2>
        {!channelMark && onYouTube && <FeedFollow key={artist} artist={artist} />}
        <Menu
          label="More actions"
          items={[
            artistVideos.length > 0 && { label: "Stats", icon: "chart", onClick: () => navigate(`/artist/${encodeURIComponent(artist)}/stats`) },
            onYouTube && { label: "All uploads", icon: "list", title: "Every video seen on the channel, with links, including ones later unlisted or deleted",
              onClick: () => navigate(`/artist/${encodeURIComponent(artist)}/uploads`) },
            { label: scanMsg || "Scan for new files", icon: "refresh", spin: scanning, disabled: scanning, keepOpen: true, onClick: handleScan },
            !channelMark && onYouTube && dl.installed && {
              label: "Download quality", icon: "download",
              hint: [qualityLabel(dlPref.quality), dlPref.auto && "auto"].filter(Boolean).join(" · "),
              items: [
                ...QUALITIES.map(q => ({
                  key: q, label: qualityLabel(q), hint: q === "best" ? "usually 1080p" : null, checked: q === dlPref.quality,
                  keepOpen: true, onClick: () => savePref(artist, { ...dlPref, quality: q }),
                })),
                { divider: true },
                { key: "auto", label: "Download new uploads automatically", checked: dlPref.auto, keepOpen: true,
                  title: "When the Inbox finds a new upload from this creator, download it at this quality. Only for followed channels; Shorts are skipped.",
                  onClick: () => savePref(artist, { ...dlPref, auto: !dlPref.auto }) },
              ],
            },
            { divider: true },
            { label: "Rename or merge", icon: "pencil", onClick: () => setRenaming(true) },
            { label: "Choose picture", icon: "image", onClick: () => setPickingPicture(true) },
            { label: "Link another channel", icon: "plus", title: "Mark another channel as the same person", onClick: () => setLinking(true) },
            { label: "Channel status", icon: "warn", hint: channelMark?.status ? CHANNEL_STATUS[channelMark.status]?.label : "Active",
              items: [
                { key: "active", label: "Active", checked: !channelMark?.status, onClick: () => channelMark?.status && handleStatus(null) },
                ...Object.entries(CHANNEL_STATUS).map(([value, st]) => ({
                  key: value, label: st.label, title: st.hint, checked: channelMark?.status === value,
                  onClick: () => channelMark?.status !== value && handleStatus(value),
                })),
              ] },
          ]}
        />
      </div>
      <ArtistRename
        artist={artist}
        editing={renaming}
        onCloseEdit={() => setRenaming(false)}
        onRenamed={async next => {
          await onScanDone?.();
          navigate(`/artist/${encodeURIComponent(next)}`, { replace: true });
        }}
        onAlias={next => navigate(`/artist/${encodeURIComponent(next)}`, { replace: true })}
      />
      {(linked.length > 0 || linking) && <div className="artist-links-row">
        {linked.length > 0 && <span className="artist-links-label">Also on</span>}
        {linked.map(n => (
          <span key={n} className="artist-link-chip">
            <Link to={`/artist/${encodeURIComponent(n)}`} className="artist-link-name">
              <img
                className="artist-link-avatar"
                src={artistThumbUrl(n)}
                alt=""
                onError={e => { e.currentTarget.style.display = "none"; }}
              />
              {n}
            </Link>
            <button className="artist-link-remove" title={`Unlink ${n}`} onClick={() => handleUnlink(n)}>
              <Icon name="close" size={11} />
            </button>
          </span>
        ))}
        {linking ? (
          <ChannelLinker
            names={allNames}
            exclude={linkExclude}
            onPick={handleLink}
            onClose={() => setLinking(false)}
          />
        ) : null}
      </div>}

      {creator && (
        <div className="creator-profile">
          {effect && <ProfileEffect effect={effect} seed={artist} />}
          {effectPrefs.enabled && <ProfileEffectMenu artist={artist} prefs={effectPrefs} />}
          <div className="creator-profile-top">
            <button className="creator-profile-avatar-btn" onClick={() => setPickingPicture(true)} title="Choose this artist's picture">
              <img
                className="creator-profile-avatar"
                src={artistThumbUrl(artist)}
                alt=""
                onLoad={e => { e.currentTarget.style.visibility = ""; }}
                onError={e => { e.currentTarget.style.visibility = "hidden"; }}
              />
              <span className="creator-profile-avatar-edit"><Icon name="image" size={14} /></span>
            </button>
            <div className="creator-profile-id">
              {safeUrl(creator.channel_url) ? (
                <a className="creator-profile-handle" href={safeUrl(creator.channel_url)} target="_blank" rel="noreferrer">
                  {creator.handle || creator.channel_url}
                </a>
              ) : creator.handle && (
                <span className="creator-profile-handle">{creator.handle}</span>
              )}
              {/* One line of facts, YouTube-style, instead of a row of boxes:
                  the videos start right under the header. */}
              {profileFacts.length > 0 && (
                <div className="creator-profile-facts">
                  {profileFacts.map(f => (
                    <span key={f.label} className="cp-fact">
                      {f.num != null && <b className="cp-num">{f.num}</b>} {f.label}
                    </span>
                  ))}
                </div>
              )}
            </div>
          </div>

          {creator.description && (
            <p
              className={`creator-profile-desc${descOpen ? " is-open" : ""}`}
              onClick={() => setDescOpen(o => !o)}
              onKeyDown={e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setDescOpen(o => !o); } }}
              tabIndex={0}
              aria-expanded={descOpen}
              title={descOpen ? undefined : "Show the whole description"}
            >
              {creator.description}
            </p>
          )}

          {(creator.email || (creator.links && creator.links.length > 0)) && (
            <div className="creator-profile-links">
              {creator.email && safeUrl(`mailto:${creator.email}`, ["mailto:"]) && (
                <a className="cp-link" href={safeUrl(`mailto:${creator.email}`, ["mailto:"])}>
                  <SocialIcon name="email" />{creator.email}
                </a>
              )}
              {(creator.links || []).filter(l => safeUrl(l.url)).map((l, i) => {
                const s = describeLink(l.url);
                return (
                  <a key={i} className="cp-link" href={safeUrl(l.url)} target="_blank" rel="noreferrer" title={l.url}>
                    <SocialIcon name={s.key} color={s.color} />
                    {s.key !== "website" && <span className="cp-link-platform">{s.label}</span>}
                    {s.detail && <span className="cp-link-detail">{s.detail}</span>}
                  </a>
                );
              })}
            </div>
          )}
        </div>
      )}

      {showTabs && (
        <div className="artist-tabs" role="tablist">
          {[["videos", "Videos"], ["wanted", "Wanted"], ["skipped", "Ignored"]].map(([k, label]) => (
            <button key={k} type="button" role="tab" aria-selected={tab === k}
                    className={`artist-tab artist-tab-${k}${tab === k ? " is-on" : ""}`}
                    disabled={!counts[k]} onClick={() => openTab(k)}>
              {label}<span className="artist-tab-n">{counts[k].toLocaleString()}</span>
            </button>
          ))}
        </div>
      )}

      {tab === "videos" && artistVideos.length > 0 && (
        <>
          <div className="grid-toolbar">
            <span className="page-count">{artistVideos.length.toLocaleString()} video{artistVideos.length !== 1 ? "s" : ""}</span>
            <span className="page-head-spacer" />
            {artistVideos.length > 1 && <SortControls sort={sort} dir={dir} onSort={setSort} onDir={setDir} />}
            <div className="layout-toggle">
              <button className={`btn-ghost${layout === "grid" ? " active" : ""}`} onClick={() => switchLayout("grid")} title="Grid view" aria-label="Grid view">
                <Icon name="grid" size={16} />
              </button>
              <button className={`btn-ghost${layout === "list" ? " active" : ""}`} onClick={() => switchLayout("list")} title="List view" aria-label="List view">
                <Icon name="list" size={16} />
              </button>
            </div>
          </div>
          <div className={layout === "list" ? "video-list" : "video-grid"}>
            {pageVideos.map(v => (
              <VideoCard
                key={v.video_id}
                video={v}
                onDelete={onDelete}
                onEdit={onEdit}
                onFetchMeta={onFetchMeta}
                playlists={playlists}
                onAddToPlaylist={onAddToPlaylist}
                layout={layout}
                hideChannel
              />
            ))}
          </div>
          <Pagination page={safePage} count={pageCount} onPage={setPage} />
        </>
      )}

      {tab === "wanted" && (
        <div className="mark-list">
          {artistWanted.map(v => (
            <MarkRow key={v.video_id} video={v} onRemoveMark={onRemoveMark}>
              {isYouTube(v) && <DownloadButton video={v} className="btn-secondary" />}
            </MarkRow>
          ))}
        </div>
      )}

      {tab === "skipped" && (
        <div className="mark-list">
          {artistIgnored.map(v => <MarkRow key={v.video_id} video={v} onRemoveMark={onRemoveMark} />)}
        </div>
      )}

      {tab === "videos" && artistVideos.length === 0 && showTabs && (
        <div className="empty">No downloaded videos yet{q ? " match the search" : ""}.</div>
      )}

      {artistVideos.length === 0 && artistWanted.length === 0 && artistIgnored.length === 0 && (
        <div className="empty">No videos found for this artist.</div>
      )}

      {pickingPicture && (
        <AvatarPicker
          artist={artist}
          videos={videos}
          onClose={() => setPickingPicture(false)}
          onSaved={() => setPictureTick(t => t + 1)}
        />
      )}
    </div>
  );
}
