import { useState, useEffect, useCallback } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { goBack } from "../lib/nav";
import { getPlaylist, removeFromPlaylist } from "../lib/api";
import { readLayout, saveLayout } from "../lib/layout";
import { sortVideos, videoMatches } from "../lib/sort";
import { useDescriptionHits } from "../lib/descSearch";
import { useSortPins } from "../lib/sortPins";
import { useRememberedPage, useRememberedState } from "../lib/usePagination";
import SortControls from "../components/SortControls";
import Pagination, { PAGE_SIZE } from "../components/Pagination";
import VideoCard from "../components/VideoCard";
import Icon from "../components/Icon";
import { usePlayer } from "../player/playerContext";

// Remount per id: the previous one's data, errors and in-flight requests
// must never show on the next.
export default function PlaylistPage(props) {
  const { id } = useParams();
  return <PlaylistPageBody key={id} {...props} />;
}

function PlaylistPageBody({ libraryVersion, query, onEdit, onFetchMeta, onPlaylistsChanged }) {
  const { playQueue } = usePlayer();
  const { id } = useParams();
  const navigate = useNavigate();
  const [playlist, setPlaylist] = useState(null);
  const [videos,   setVideos]   = useState([]);
  const [error,    setError]    = useState(null);
  const [layout, setLayout] = useState(readLayout);
  const [sort,   setSort]   = useRememberedState(`playlist:${id}:sort`, "upload");
  const [dir,    setDir]    = useRememberedState(`playlist:${id}:dir`, "desc");

  const load = useCallback(async () => {
    try {
      const r = await getPlaylist(id);
      if (!r.ok) throw new Error(r.error || "not found");
      setPlaylist(r.playlist);
      setVideos(r.videos);
      setError(null);
    } catch (e) {
      setError(e.status === 404 ? "This playlist doesn't exist (it may have been deleted)." : "Could not load this playlist.");
    }
  }, [id]);

  useEffect(() => { load(); }, [load, libraryVersion]);   // an edit elsewhere shows here too

  const q = (query || "").trim();
  const pins = useSortPins();   // videos fetched seconds ago hold their slot
  const descHits = useDescriptionHits(q);
  const [page, setPage] = useRememberedPage(`playlist:${id}`, [q, sort, dir]);

  function switchLayout(next) {
    setLayout(next);
    saveLayout(next);
  }

  async function handleRemove(videoId) {
    try {
      const r = await removeFromPlaylist(id, videoId);
      if (r && r.ok === false) return;
      setVideos(prev => prev.filter(v => v.video_id !== videoId));
      onPlaylistsChanged?.().catch(() => {});   // the Playlists page shows counts
    } catch { /* offline: the video stays listed */ }
  }

  async function handleFetchMeta(videoId) {
    await onFetchMeta(videoId);
    await load();
  }

  if (error) {
    return (
      <div className="card">
        <div className="artist-page-header">
          <button className="btn-secondary btn-back" onClick={() => goBack(navigate)}>
            <Icon name="back" size={15} />Back
          </button>
          <h2 className="artist-page-title">Playlist</h2>
        </div>
        <div className="empty">{error}</div>
      </div>
    );
  }

  const sorted = sortVideos(q ? videos.filter(v => videoMatches(v, q, descHits)) : videos, sort, dir, pins);
  const pageCount = Math.max(1, Math.ceil(sorted.length / PAGE_SIZE));
  const safePage = Math.min(page, pageCount);
  const pageVideos = sorted.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE);

  return (
    <div className="card">
      <div className="artist-page-header">
        <button className="btn-secondary btn-back" onClick={() => goBack(navigate)}>
          <Icon name="back" size={15} />Back
        </button>
        <h2 className="artist-page-title">{playlist ? playlist.name : "…"}</h2>
        {videos.length > 0 && (
          <button
            className="btn-primary btn-export"
            onClick={() => playQueue(
              sorted.map(v => ({ video_id: v.video_id, video_title: v.title, start_secs: 0, end_secs: null })),
              { playlistName: playlist?.name },
            )}
          >
            <Icon name="play" size={13} className="icon-fill" />Play all
          </button>
        )}
      </div>
      {/* Count, sort and view above the grid, as on the artist and tag pages. */}
      {videos.length > 0 && (
        <div className="grid-toolbar">
          <span className="page-count">{videos.length.toLocaleString()} video{videos.length !== 1 ? "s" : ""}</span>
          <span className="page-head-spacer" />
          {videos.length > 1 && <SortControls sort={sort} dir={dir} onSort={setSort} onDir={setDir} />}
          <div className="layout-toggle">
            <button className={`btn-ghost${layout === "grid" ? " active" : ""}`} onClick={() => switchLayout("grid")} title="Grid view" aria-label="Grid view"><Icon name="grid" size={16} /></button>
            <button className={`btn-ghost${layout === "list" ? " active" : ""}`} onClick={() => switchLayout("list")} title="List view" aria-label="List view"><Icon name="list" size={16} /></button>
          </div>
        </div>
      )}

      {videos.length === 0 ? (
        <div className="empty">Playlist is empty. Add videos with the + button on any video card.</div>
      ) : sorted.length === 0 ? (
        <div className="empty">No videos match "{q}".</div>
      ) : (
        <>
          <div className={layout === "list" ? "video-list" : "video-grid"}>
            {pageVideos.map(v => (
              <VideoCard
                key={v.video_id}
                video={v}
                onEdit={onEdit}
                onFetchMeta={handleFetchMeta}
                onRemoveFromList={handleRemove}
                layout={layout}
              />
            ))}
          </div>
          <Pagination page={safePage} count={pageCount} onPage={setPage} />
        </>
      )}
    </div>
  );
}
