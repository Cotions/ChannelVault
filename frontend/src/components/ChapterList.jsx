import { useEffect, useRef, useState } from "react";
import { fmtTime } from "../lib/fmt";
import { chapterAt, partForChapter } from "../lib/chapters";
import Icon from "./Icon";

/* The video's chapters as a short clickable list: a click seeks there, the one
   playing is lit. Like the segment list it listens to the <video> itself and
   answers only when the playing chapter changes, not on every tick.
   Chapters are the creator's, for finding your way: they never become parts
   (or reach tags and search) on their own. A chapter one of your parts lines
   up with says so; any other can be copied into a part with one click. */
export default function ChapterList({ chapters = [], source, videoRef, playbackKey, onSeek,
                                      parts = [], busy = false, onMakePart, onShowPart }) {
  const [current, setCurrent] = useState(-1);
  const listRef = useRef(null);

  useEffect(() => {
    const el = videoRef?.current;
    const update = () => {
      const i = chapterAt(chapters, el ? el.currentTime || 0 : 0);
      setCurrent(prev => (prev === i ? prev : i));
    };
    update();
    if (!el) return;
    const events = ["timeupdate", "seeked", "loadedmetadata", "emptied"];
    events.forEach(ev => el.addEventListener(ev, update));
    return () => events.forEach(ev => el.removeEventListener(ev, update));
  }, [videoRef, playbackKey, chapters]);

  // Keep the lit row in view inside the list, without scrolling the page.
  useEffect(() => {
    const box = listRef.current, row = box?.children[current];
    if (!row) return;
    if (row.offsetTop < box.scrollTop || row.offsetTop + row.offsetHeight > box.scrollTop + box.clientHeight)
      box.scrollTop = row.offsetTop - box.clientHeight / 2 + row.offsetHeight / 2;
  }, [current]);

  if (!chapters.length) return null;
  return (
    <section className="chap">
      <div className="chap-head">
        <Icon name="list" size={14} /> Chapters
        <span className="chap-count">{chapters.length}</span>
        {source === "description" && <span className="chap-src" title="Read from the timestamps in the description">from description</span>}
      </div>
      <div className="chap-list" ref={listRef}>
        {chapters.map((c, i) => {
          const part = partForChapter(c, parts);
          return (
            <div key={`${c.start}-${i}`} className={`chap-item${i === current ? " is-on" : ""}`}>
              <button type="button" className="chap-row" onClick={() => onSeek?.(c.start)}
                      title={`Play from ${fmtTime(c.start)}`}>
                <span className="chap-time">{fmtTime(c.start)}</span>
                <span className="chap-title">{c.title || <i>Chapter {i + 1}</i>}</span>
              </button>
              {part ? (
                <button type="button" className="chap-part" onClick={() => onShowPart?.(part)}
                        title={`Your part "${part.title || "Untitled"}" lines up with this chapter`}>
                  <Icon name="check" size={11} />part
                </button>
              ) : onMakePart && (
                <button type="button" className="chap-make" disabled={busy} onClick={() => onMakePart(c)}
                        title="Make a part from this chapter, to tag it">
                  <Icon name="plus" size={12} />
                </button>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}
