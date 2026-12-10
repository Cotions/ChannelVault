/* Index of the chapter playing at `secs`: the last one started by then, -1
   before the first (or with none). Chapters come sorted from the backend. */
export function chapterAt(chapters, secs) {
  let i = -1;
  for (let k = 0; k < (chapters?.length || 0); k++) {
    if (chapters[k].start <= secs + 0.05) i = k; else break;
  }
  return i;
}

/* A part and a chapter match when the part was made from that chapter (it
   remembers where the chapter started, even after being moved) or simply
   starts within a second of it. */
function matches(part, chapter) {
  if (part.chapter_start != null) return Math.abs(part.chapter_start - chapter.start) < 0.5;
  return Math.abs(part.start_secs - chapter.start) < 1;
}
export function partForChapter(chapter, parts) {
  return parts?.find(p => matches(p, chapter)) || null;
}
export function chapterForPart(part, chapters) {
  return chapters?.find(c => matches(part, c)) || null;
}
