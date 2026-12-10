import { useEffect, useRef, useState } from "react";
import { fmtTime } from "../lib/fmt";
import { chapterAt } from "../lib/chapters";
import Icon from "./Icon";

/* The video's chapters as a short clickable list: a click seeks there, the one
   playing is lit. Like the segment list it listens to the <video> itself and
   answers only when the playing chapter changes, not on every tick. */
export default function ChapterList({ chapters = [], source, videoRef, playbackKey, onSeek }) {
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
        {chapters.map((c, i) => (
          <button
            key={`${c.start}-${i}`}
            type="button"
            className={`chap-row${i === current ? " is-on" : ""}`}
            onClick={() => onSeek?.(c.start)}
            title={`Play from ${fmtTime(c.start)}`}
          >
            <span className="chap-time">{fmtTime(c.start)}</span>
            <span className="chap-title">{c.title || <i>Chapter {i + 1}</i>}</span>
          </button>
        ))}
      </div>
    </section>
  );
}
