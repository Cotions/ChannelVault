import { isYouTube } from "./source";

// What is left of a video on YouTube, grouped the way Stats counts it.
// Geo-blocked and age-gated videos are still up for the public, just gated.
// Unfetched videos (no availability yet) belong to none of these.
export const AVAIL_GROUPS = {
  public:  { label: "still public", states: ["available", "geo", "age"] },
  deleted: { label: "deleted",      states: ["deleted", "unavailable"] },
  private: { label: "private",      states: ["private"] },
  members: { label: "members only", states: ["members"] },
};

export function inAvailGroup(video, key) {
  const g = AVAIL_GROUPS[key];
  return !!g && isYouTube(video) && g.states.includes(video.availability);
}

// The library filtered to one group, optionally within one channel.
export function availListUrl(key, artist) {
  const p = new URLSearchParams({ avail: key });
  if (artist) p.set("artist", artist);
  return `/?${p}`;
}
