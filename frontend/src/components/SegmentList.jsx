import { useEffect, useRef, useState } from "react";
import { fmtTime, parseTime } from "../lib/fmt";
import { chapterForPart } from "../lib/chapters";
import TagChip from "./TagChip";
import TagPicker from "./TagPicker";
import Icon from "./Icon";

const emptyForm = () => ({ start: "", end: "", title: "", tags: [] });

/* Which rows the playhead is inside, as a string of ids. The list used to take
   the position as a prop, which rerendered the page around it on every tick of
   a video left playing; this answers only when a row is entered or left. */
function useActiveSegments(videoRef, key, segments) {
  const [active, setActive] = useState("");
  useEffect(() => {
    const el = videoRef?.current;
    const update = () => {
      const t = el ? el.currentTime || 0 : 0;
      const ids = segments.filter(s => t >= s.start_secs && t < s.end_secs).map(s => s.id).join(",");
      setActive(prev => (prev === ids ? prev : ids));
    };
    update();
    if (!el) return;
    const events = ["timeupdate", "seeked", "loadedmetadata", "emptied"];
    events.forEach(ev => el.addEventListener(ev, update));
    return () => events.forEach(ev => el.removeEventListener(ev, update));
  }, [videoRef, key, segments]);
  return active;
}

/* Every segment of one video as editable rows, plus the form for a new one.
   Time fields accept "12:30", "1:02:09" or plain seconds; the "now" buttons
   copy the playhead so a range can be marked while watching. */
export default function SegmentList({
  segments = [], chapters = [], allTags = [], videoRef, playbackKey, duration = 0,
  onSeek, selectedId, onSelect,
  onCreate, onUpdate, onDelete, onAddTag, onRemoveTag,
  playTags = [], onPlayTag, busy = false,
}) {
  const [showForm,   setShowForm]   = useState(false);
  const [form,       setForm]       = useState(emptyForm);
  const [formErr,    setFormErr]    = useState(null);
  const [editingId,  setEditingId]  = useState(null);
  const [edit,       setEdit]       = useState(emptyForm);
  const [editErr,    setEditErr]    = useState(null);
  const [confirmId,  setConfirmId]  = useState(null);
  const [taggingId,  setTaggingId]  = useState(null);
  const activeIds = useActiveSegments(videoRef, playbackKey, segments);
  // The "now" buttons read the playhead when pressed rather than on every tick.
  const now = () => fmtTime(videoRef?.current?.currentTime || 0);
  // Opening the form starts the part where the video is, so marking one is
  // "Mark a part", watch, "now" on End, Save.
  // On a phone the form opens below the fold, its Save under the tab bar.
  const formRef = useRef(null);
  useEffect(() => {
    if (showForm) formRef.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [showForm]);

  function openForm() {
    setFormErr(null);
    if (showForm) { setShowForm(false); return; }
    setForm(f => ({ ...f, start: now() }));
    setShowForm(true);
  }

  useEffect(() => {
    if (confirmId == null && editingId == null && !showForm) return;
    function onKey(e) {
      if (e.key !== "Escape") return;
      setConfirmId(null); setEditingId(null); setEditErr(null); setTaggingId(null);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [confirmId, editingId, showForm]);

  function set(k, v) { setForm(f => ({ ...f, [k]: v })); }
  function setEd(k, v) { setEdit(e => ({ ...e, [k]: v })); }

  /* Shared by the new-segment form and the row editor: times have to parse,
     the range has to run forwards and it has to start inside the video. */
  function readTimes(start, end) {
    if (!String(start).trim()) return { error: "Add a start time." };
    if (!String(end).trim())   return { error: "Add an end time, or press now when the part ends." };
    const a = parseTime(start), b = parseTime(end);
    if (a == null || b == null)    return { error: "Times look like 12:30 or 1:02:09." };
    if (b <= a)                    return { error: "End must come after start." };
    if (duration && a >= duration) return { error: "Start is past the end of the video." };
    return { start: a, end: Math.min(b, duration || b) };
  }

  async function submit(e) {
    e.preventDefault();
    const times = readTimes(form.start, form.end);
    if (times.error) { setFormErr(times.error); return; }
    setFormErr(null);
    const ok = await onCreate?.({ start_secs: times.start, end_secs: times.end, title: form.title.trim() || null, tags: form.tags.map(t => t.name) });
    if (ok !== false) { setForm(emptyForm()); setShowForm(false); }
    else setFormErr("Couldn't save the part.");
  }

  function startEdit(s) {
    setEditingId(s.id);
    setEditErr(null);
    setEdit({ start: fmtTime(s.start_secs), end: fmtTime(s.end_secs), title: s.title || "", tags: [] });
  }
  async function saveEdit(s) {
    const times = readTimes(edit.start, edit.end);
    if (times.error) { setEditErr(times.error); return; }
    const title = edit.title.trim() || null;
    const fields = {};
    // The editor shows whole seconds; only send a time the user actually
    // changed, or renaming a chapter at 125.46s would move it to 125.
    if (edit.start.trim() !== fmtTime(s.start_secs)) fields.start_secs = times.start;
    if (edit.end.trim()   !== fmtTime(s.end_secs))   fields.end_secs   = times.end;
    if (title !== (s.title || null))  fields.title      = title;
    // Keep the editor (and what was typed) until the save went through.
    if (Object.keys(fields).length && (await onUpdate?.(s.id, fields)) === false) {
      setEditErr("Couldn't save the change.");
      return;
    }
    setEditingId(null);
    setEditErr(null);
  }

  const sorted = [...segments].sort((a, b) => a.start_secs - b.start_secs);

  return (
    <div className="seg-list">
      <div className="seg-list-head">
        <div className="card-title" style={{ margin: 0 }}>
          Parts {segments.length > 0 && <span className="page-count">{segments.length}</span>}
        </div>
        {!showForm && (
          <button className="btn-primary btn-export seg-mark" onClick={openForm} disabled={busy} title="Starts at the current position">
            <Icon name="plus" size={14} /> Mark a part
          </button>
        )}
      </div>

      {playTags.length > 0 && (
        <div className="seg-play">
          <span className="seg-play-label">Play</span>
          {playTags.map(t => (
            <button
              key={t.id}
              type="button"
              className="vp-play-tag"
              style={{ borderColor: `${t.color}66`, color: t.color }}
              onClick={() => onPlayTag?.(t)}
              title={`Play this video's ${t.name} parts back to back`}
            >
              <Icon name="play" size={11} className="icon-fill" /> {t.name} parts
            </button>
          ))}
        </div>
      )}

      {showForm && (
        <form className="seg-form" onSubmit={submit} ref={formRef}>
          <div className="seg-form-row">
            <label>
              Start
              <span className="seg-time-field">
                <input value={form.start} placeholder="0:00" onChange={e => set("start", e.target.value)} autoFocus />
                <button type="button" className="seg-now" onClick={() => set("start", now())} title="Use the current position">now</button>
              </span>
            </label>
            <label>
              End
              <span className="seg-time-field">
                <input value={form.end} onChange={e => set("end", e.target.value)} />
                <button type="button" className="seg-now" onClick={() => set("end", now())} title="Use the current position">now</button>
              </span>
            </label>
            <label className="seg-form-title">
              Title
              <input value={form.title} placeholder="Optional" onChange={e => set("title", e.target.value)} />
            </label>
          </div>
          <div className="seg-form-row">
            <label style={{ flex: 1 }}>
              Tags
              <TagPicker
                allTags={allTags}
                selected={form.tags}
                onAdd={name => set("tags", [...form.tags, { name, color: allTags.find(t => t.name.toLowerCase() === name.toLowerCase())?.color }])}
                onRemove={t => set("tags", form.tags.filter(x => x.name !== t.name))}
                placeholder="Type a tag and press Enter"
              />
            </label>
          </div>
          {formErr && <div className="msg show err">{formErr}</div>}
          <div className="modal-actions" style={{ marginTop: 4 }}>
            <button type="button" className="btn-secondary" onClick={() => { setShowForm(false); setFormErr(null); }}>Cancel</button>
            <button type="submit" className="btn-primary" disabled={busy}>Save part</button>
          </div>
        </form>
      )}

      {sorted.length === 0 && !showForm && (
        <div className="empty seg-empty">
          No parts yet. Press <b>Mark a part</b> while watching to save a stretch you like.
        </div>
      )}

      {sorted.map(s => {
        const active = activeIds.split(",").includes(String(s.id));
        const color  = s.tags?.[0]?.color;
        return (
          <div
            key={s.id}
            className={`seg-row${active ? " is-active" : ""}${s.id === selectedId ? " is-selected" : ""}`}
            style={color ? { "--seg-color": color } : undefined}
            onClick={() => onSelect?.(s.id)}
          >
            {editingId === s.id ? (
              <form
                className="seg-edit"
                onClick={e => e.stopPropagation()}
                onSubmit={e => { e.preventDefault(); saveEdit(s); }}
              >
                <div className="seg-edit-fields">
                  <span className="seg-edit-times">
                  <span className="seg-time-field">
                    <input
                      className="seg-edit-time"
                      value={edit.start}
                      autoFocus
                      aria-label="Start"
                      onChange={e => setEd("start", e.target.value)}
                    />
                    <button type="button" className="seg-now" onClick={() => setEd("start", now())} title="Use the current position">now</button>
                  </span>
                  <span className="seg-time-sep">→</span>
                  <span className="seg-time-field">
                    <input
                      className="seg-edit-time"
                      value={edit.end}
                      aria-label="End"
                      onChange={e => setEd("end", e.target.value)}
                    />
                    <button type="button" className="seg-now" onClick={() => setEd("end", now())} title="Use the current position">now</button>
                  </span>
                  </span>
                  <input
                    className="seg-title-input"
                    value={edit.title}
                    placeholder="What happens here"
                    aria-label="Title"
                    onChange={e => setEd("title", e.target.value)}
                  />
                  <button type="submit" className="btn-primary btn-export" disabled={busy}>Save</button>
                  <button type="button" className="icon-btn" onClick={() => { setEditingId(null); setEditErr(null); }} title="Cancel (Esc)">
                    <Icon name="close" size={14} />
                  </button>
                </div>
                {editErr && <div className="msg show err seg-edit-err">{editErr}</div>}
              </form>
            ) : (
              <>
              <button type="button" className="seg-time" onClick={e => { e.stopPropagation(); onSeek?.(s.start_secs); }} title="Play from here">
                <Icon name="play" size={11} />
                <span>{fmtTime(s.start_secs)}</span>
                <span className="seg-time-sep">→</span>
                <span>{fmtTime(s.end_secs)}</span>
              </button>

              <div className="seg-main">
                <div className="seg-title" onDoubleClick={() => startEdit(s)} title="Double-click to edit">
                  {s.title || <span className="seg-untitled">Untitled</span>}
                  {(() => {
                    const c = chapterForPart(s, chapters);
                    return c && <span className="seg-source" title={`Lines up with the chapter "${c.title || fmtTime(c.start)}"`}>chapter</span>;
                  })()}
                </div>
                <div className="seg-tags" onClick={e => e.stopPropagation()}>
                {(s.tags || []).map(t => (
                  <TagChip key={t.id} tag={t} size="sm" link onRemove={() => onRemoveTag?.(s.id, t.id)} title={t.source === "rule" ? `${t.name} (from a keyword rule)` : undefined} />
                ))}
                {taggingId === s.id ? (
                  <TagPicker
                    compact autoFocus
                    allTags={allTags}
                    selected={[]}
                    onAdd={async name => { await onAddTag?.(s.id, name); setTaggingId(null); }}
                    placeholder="Tag…"
                  />
                ) : (
                  <button type="button" className="seg-add-tag" onClick={() => setTaggingId(s.id)} title="Tag this part">
                    <Icon name="plus" size={12} /> Tag
                  </button>
                )}
                </div>
              </div>

              <div className="seg-row-actions" onClick={e => e.stopPropagation()}>
                <button className="icon-btn" onClick={() => startEdit(s)} title="Edit times and title"><Icon name="pencil" size={14} /></button>
              {confirmId === s.id ? (
                <>
                  <button className="btn-danger btn-export" autoFocus onClick={async () => { setConfirmId(null); await onDelete?.(s.id); }}>Delete</button>
                  <button className="icon-btn" onClick={() => setConfirmId(null)} title="Cancel (Esc)"><Icon name="close" size={14} /></button>
                </>
              ) : (
                <button className="icon-btn icon-btn-danger" onClick={() => setConfirmId(s.id)} title="Delete part"><Icon name="trash" size={14} /></button>
              )}
              </div>
              </>
            )}
          </div>
        );
      })}
    </div>
  );
}
