import { useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import { sortVideos, videoMatches, hasAllTags } from "../lib/sort";
import { useDescriptionHits } from "../lib/descSearch";
import { useSortPins } from "../lib/sortPins";
import { useRememberedPage, useRememberedState } from "../lib/usePagination";
import SortControls from "../components/SortControls";
import Pagination, { PAGE_SIZE } from "../components/Pagination";
import VideoCard from "../components/VideoCard";
import TagChip from "../components/TagChip";
import Icon from "../components/Icon";
import { AVAIL_GROUPS, inAvailGroup } from "../lib/availability";
import { artistsOf } from "../lib/artists";

export default function Overview({ videos, playlists, tags = [], tagIds = [], onTagIds, query, onAddToPlaylist, onDelete, onEdit, onFetchMeta, loading = false }) {
  const [browseSort, setBrowseSort] = useRememberedState("home:sort", "upload");
  const [browseDir,  setBrowseDir]  = useRememberedState("home:dir", "desc");
  const pins = useSortPins();   // videos fetched seconds ago hold their slot

  // Stats links here with ?avail=deleted (and &artist= from a channel's Stats)
  // to list what is gone from YouTube. Unknown values are ignored.
  const [params, setParams] = useSearchParams();
  const avail  = AVAIL_GROUPS[params.get("avail")] ? params.get("avail") : null;
  const artist = avail ? params.get("artist") : null;
  function clearAvail() {
    const next = new URLSearchParams(params);
    next.delete("avail"); next.delete("artist");
    setParams(next, { replace: true });
  }

  const q = (query || "").trim();
  const tagKey = tagIds.join(",");   // primitives only for the page-reset deps
  const [page, setPage] = useRememberedPage("home", [q, browseSort, browseDir, tagKey, avail, artist]);
  const descHits = useDescriptionHits(q);
  const browse = useMemo(() => {
    let filtered = q ? videos.filter(v => videoMatches(v, q, descHits)) : videos;
    if (tagIds.length) filtered = filtered.filter(v => hasAllTags(v, tagIds));
    if (avail) filtered = filtered.filter(v => inAvailGroup(v, avail));
    if (artist) filtered = filtered.filter(v => artistsOf(v).includes(artist));
    return sortVideos(filtered, browseSort, browseDir, pins);
  }, [videos, browseSort, browseDir, q, tagIds, pins, descHits, avail, artist]);

  // What the header's tag menu has switched on, in the order it was picked.
  const activeTags = tagIds.map(id => tags.find(t => t.id === id)).filter(Boolean);
  function dropTag(id) { onTagIds?.(ids => ids.filter(x => x !== id)); }

  const pageCount = Math.max(1, Math.ceil(browse.length / PAGE_SIZE));
  const safePage = Math.min(page, pageCount);
  const pageVideos = browse.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE);

  const cardProps = { onDelete, onEdit, onFetchMeta, playlists, onAddToPlaylist };

  return (
    <>
    <div className="card">
      <div className="page-head">
        <h2 className="page-title">{q ? "Results" : "Videos"}</h2>
        {!loading && <span className="page-count" title={q ? "Matches titles, channels, tags and descriptions" : undefined}>
          {q
            ? `${browse.length.toLocaleString()} for “${q}”`
            : browse.length.toLocaleString()}
        </span>}
        {activeTags.length > 0 && (
          <span className="page-head-tags">
            {activeTags.map(t => <TagChip key={t.id} tag={t} size="sm" onRemove={() => dropTag(t.id)} />)}
          </span>
        )}
        {avail && (
          <span className="page-head-filter">
            {AVAIL_GROUPS[avail].label} on YouTube{artist ? ` · ${artist}` : ""}
            <button className="page-head-filter-x" onClick={clearAvail} aria-label="Show all videos" title="Show all videos">
              <Icon name="close" size={12} />
            </button>
          </span>
        )}
        <div className="page-head-spacer" />
        <div className="sort-controls">
          <SortControls sort={browseSort} dir={browseDir} onSort={setBrowseSort} onDir={setBrowseDir} />
        </div>
      </div>
      {browse.length === 0 ? (
        <div className="empty">
          {q ? "No matches." : avail ? "No videos left in this list." : tagIds.length ? (
            <>No videos carry {tagIds.length > 1 ? "all of" : ""} {tagIds.map(id => tags.find(t => t.id === id)).filter(Boolean).map(t => <TagChip key={t.id} tag={t} size="sm" />)}</>
          ) : loading ? "Loading your library…" : "No videos yet. Add a watch folder in Settings, then scan it."}
        </div>
      ) : (
        <>
          <div className="video-grid">
            {pageVideos.map(v => <VideoCard key={v.video_id} video={v} {...cardProps} />)}
          </div>
          <Pagination page={safePage} count={pageCount} onPage={setPage} />
        </>
      )}
    </div>
    </>
  );
}
