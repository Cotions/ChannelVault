/* Index of the chapter playing at `secs`: the last one started by then, -1
   before the first (or with none). Chapters come sorted from the backend. */
export function chapterAt(chapters, secs) {
  let i = -1;
  for (let k = 0; k < (chapters?.length || 0); k++) {
    if (chapters[k].start <= secs + 0.05) i = k; else break;
  }
  return i;
}
