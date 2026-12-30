(() => {
  "use strict";
  const field = name => document.getElementById("lyrics-" + name);
  const input = field("input");
  const tools = field("tools"), feedback = field("feedback"), display = field("display");
  const autoStatus = document.getElementById("lyrics-auto-status");
  const sourceNote = document.getElementById("lyrics-source");
  const loading = document.getElementById("lyrics-loading");
  const loadingTitle = document.getElementById("lyrics-loading-title");
  const loadingDetail = document.getElementById("lyrics-loading-detail");
  const loadingSteps = Array.from(document.querySelectorAll("#lyrics-loading-steps li"));
  const loadingElapsed = document.getElementById("lyrics-loading-elapsed");
  let current, search, timedLines = null;

  const LOADER_STAGES = {
    lyrics: {
      title: "Finding your lyrics…",
      detail: "Checking LRCLIB for a verified match and cleaning timestamp markup.",
      step: 0
    },
    starting: {
      title: "Starting chord sync…",
      detail: "Sending your lyrics to the local chord alignment worker.",
      step: 1
    },
    queued: {
      title: "Chord sync queued — high volume",
      detail: "There's a high volume of requests at the moment. Please wait — your chord sync is in the queue and will start automatically.",
      step: 1
    },
    preparing: {
      title: "Preparing the song…",
      detail: "Decoding the recording so the aligner can listen for the sung words.",
      step: 1
    },
    analyzing: {
      title: "Analyzing the song…",
      detail: "Listening to the recording and finding where each lyric word is sung.",
      step: 1,
      hints: [
        [15000, "Matching the sung words to your lyrics…"],
        [45000, "Still matching lyric timing. Longer songs can take a few minutes."]
      ]
    },
    syncing: {
      title: "Syncing chords to lyrics…",
      detail: "Placing each chord above the right lyric word.",
      step: 2
    },
    finishing: {
      title: "Finishing chord sync…",
      detail: "Your synced chord sheet is almost ready.",
      step: 3
    }
  };
  let loadingActive = false, loadingStage = null, loadingStarted = 0;
  let loadingStageStarted = 0, loadingTick = null, loadingHints = [];

  function clearLoadingTimers() {
    if (loadingTick) { clearInterval(loadingTick); loadingTick = null; }
    loadingHints.forEach(timer => clearTimeout(timer));
    loadingHints = [];
  }

  function renderLoadingElapsed() {
    if (!loadingElapsed) return;
    const seconds = Math.max(0, Math.floor((Date.now() - loadingStarted) / 1000));
    const minutes = Math.floor(seconds / 60);
    loadingElapsed.textContent = minutes > 0
      ? minutes + " min " + (seconds % 60) + " sec elapsed"
      : seconds + " sec elapsed";
  }

  function applyLoadingStage(name) {
    const stage = LOADER_STAGES[name] || LOADER_STAGES.analyzing;
    if (loadingTitle) loadingTitle.textContent = stage.title;
    if (loadingDetail) loadingDetail.textContent = stage.detail;
    loadingSteps.forEach((item, index) => {
      item.classList.toggle("is-active", index === stage.step);
      item.classList.toggle("is-done", index < stage.step || stage.step >= loadingSteps.length);
    });
    loadingHints.forEach(timer => clearTimeout(timer));
    loadingHints = [];
    if (stage.hints) {
      const inStage = Date.now() - loadingStageStarted;
      stage.hints.forEach(([after, detail]) => {
        const delay = Math.max(0, after - inStage);
        loadingHints.push(setTimeout(() => {
          if (loadingActive && loadingStage === name && loadingDetail) {
            loadingDetail.textContent = detail;
          }
        }, delay));
      });
    }
  }

  function showLoading(stage) {
    if (!loading) return;
    const name = LOADER_STAGES[stage] ? stage : "analyzing";
    if (!loadingActive) {
      loadingActive = true;
      loadingStarted = Date.now();
      loadingTick = setInterval(renderLoadingElapsed, 1000);
    }
    if (loadingStage !== name) {
      loadingStage = name;
      loadingStageStarted = Date.now();
      applyLoadingStage(name);
    }
    loading.hidden = false;
    renderLoadingElapsed();
  }

  function hideLoading() {
    if (!loading) return;
    clearLoadingTimers();
    loadingActive = false;
    loadingStage = null;
    loading.hidden = true;
  }

  window.lyricsLoader = {
    show: showLoading,
    hide: hideLoading,
    visible: () => Boolean(loadingActive)
  };

  function sourceName(source) {
    return source === "lrclib" ? "LRCLIB" : source === "lyrics.ovh" ? "lyrics.ovh" : "";
  }
  function showSource(source, reused) {
    if (!sourceNote) return;
    const label = sourceName(source);
    sourceNote.textContent = label ? "Saved lyric text from " + label + "." : "";
    sourceNote.hidden = !sourceNote.textContent;
  }
  function clearSource() {
    if (!sourceNote) return;
    sourceNote.textContent = "";
    sourceNote.hidden = true;
  }

  const SECTION_NAMES = {
    verse: "Verse", chorus: "Chorus", "pre-chorus": "Pre-Chorus", bridge: "Bridge",
    intro: "Intro", outro: "Outro", hook: "Hook", refrain: "Refrain",
    instrumental: "Instrumental", interlude: "Interlude", tag: "Tag", ending: "Ending"
  };

  function sectionName(line) {
    const match = /^\s*\[([^\]]+)\]\s*$/.exec(line);
    if (!match) return null;
    const key = match[1].toLowerCase().replace(/pre[\s-]*chorus/g, "pre-chorus")
      .replace(/\d+/g, "").replace(/[^a-z\- ]/g, "").trim().split(/\s+/)[0];
    return SECTION_NAMES[key] || null;
  }

  function fold(line) {
    return line.normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
      .toLowerCase().replace(/\([^)]*\)/g, " ").replace(/['’]/g, "")
      .replace(/\b(?:oh+|ooh+|ah+|yeah+|ya+|whoa+|woah+)\b/g, " ")
      .replace(/[^a-z0-9]+/g, " ").replace(/\s+/g, " ").trim();
  }

  function soften(line) {
    return fold(line).replace(/^(?:youre|you are)\s+/, "");
  }

  function vocableLine(line) {
    const raw = line.normalize("NFKD").toLowerCase().replace(/[^a-z\s-]/g, " ").trim();
    if (!raw) return false;
    return raw.split(/\s+/).every(word => word.split("-").every(part =>
      /^(?:ayo|ay|wa+|oh+|ooh+|ah+|yeah+|ya+|hey+|na+|la+|woah+|whoa+|mmm+|hmm+)$/.test(part)));
  }

  function vocableRatio(lines) {
    const sung = lines.filter(line => !/^\([^)]*\)$/.test(line.trim()));
    if (!sung.length) return 0;
    return sung.filter(vocableLine).length / sung.length;
  }

  function sameBlock(left, right) {
    const a = new Set(left.split("|").filter(Boolean));
    const b = new Set(right.split("|").filter(Boolean));
    if (!a.size || !b.size) return false;
    let shared = 0;
    for (const line of a) if (b.has(line)) shared += 1;
    return shared / (a.size + b.size - shared) >= 0.5;
  }

  function stanzasOf(text) {
    const stanzas = [];
    let current = { label: null, lines: [] };
    const push = () => {
      if (current.lines.length) stanzas.push(current);
      current = { label: null, lines: [] };
    };
    for (const raw of text.split("\n")) {
      const line = raw.trim();
      if (!line) { if (current.lines.length) push(); continue; }
      const marked = sectionName(line);
      if (marked) {
        if (current.lines.length) push();
        current.label = marked;
        continue;
      }
      current.lines.push(line);
    }
    if (current.lines.length) push();
    return stanzas;
  }

  function inferSections(stanzas) {
    if (stanzas.length < 2 || stanzas.some(stanza => stanza.label)) return stanzas;
    const keys = stanzas.map(stanza => stanza.lines.map(soften).filter(Boolean).join("|"));
    const parent = keys.map((_, index) => index);
    const find = index => parent[index] === index ? index : (parent[index] = find(parent[index]));
    for (let i = 0; i < keys.length; i += 1) {
      for (let j = i + 1; j < keys.length; j += 1) {
        if (sameBlock(keys[i], keys[j])) parent[find(j)] = find(i);
      }
    }
    const ids = keys.map((_, index) => find(index));
    const vocable = stanzas.map(stanza => vocableRatio(stanza.lines) >= 0.6);
    const count = new Map();
    const firstOf = new Map();
    ids.forEach((id, index) => {
      if (!firstOf.has(id)) firstOf.set(id, index);
      if (!vocable[index]) count.set(id, (count.get(id) || 0) + 1);
    });
    const labels = stanzas.map((_, index) => vocable[index] ? "Tag" : null);
    const verseId = ids.find((id, index) => !vocable[index]);
    if (verseId === undefined) return applyLabels(stanzas, labels);
    let chorusId = null;
    let chorusCount = 0;
    for (const [id, total] of count) {
      if (id === verseId) continue;
      const earlier = chorusId !== null && total === chorusCount && firstOf.get(id) < firstOf.get(chorusId);
      if (total > chorusCount || earlier) { chorusCount = total; chorusId = id; }
    }
    const chorusIds = new Set();
    if (chorusCount >= 2) chorusIds.add(chorusId);
    let grew = chorusIds.size > 0;
    while (grew) {
      grew = false;
      for (const [id, total] of count) {
        if (chorusIds.has(id) || id === verseId || total < 2) continue;
        let hits = 0;
        let seen = 0;
        ids.forEach((current, index) => {
          if (current !== id) return;
          seen += 1;
          if (index > 0 && chorusIds.has(ids[index - 1])) hits += 1;
        });
        if (seen && hits / seen >= 0.75) { chorusIds.add(id); grew = true; }
      }
    }
    const firstChorus = ids.findIndex(id => chorusIds.has(id));
    let preId = null;
    for (let index = firstChorus - 1; index >= 0; index -= 1) {
      const id = ids[index];
      if (vocable[index] || id === verseId || chorusIds.has(id)) continue;
      if ((count.get(id) || 0) >= 2) { preId = id; break; }
    }
    ids.forEach((id, index) => {
      if (labels[index]) return;
      if (id === verseId) labels[index] = "Verse";
      else if (chorusIds.has(id)) labels[index] = "Chorus";
      else if (id === preId) labels[index] = "Pre-Chorus";
      else labels[index] = firstChorus >= 0 && index > firstChorus ? "Bridge" : "Verse";
    });
    return applyLabels(stanzas, labels);
  }

  function applyLabels(stanzas, labels) {
    const grouped = [];
    stanzas.forEach((stanza, index) => {
      const label = labels ? labels[index] : stanza.label;
      const last = grouped[grouped.length - 1];
      if (last && last.label === label) last.lines.push(...stanza.lines);
      else grouped.push({ label, lines: stanza.lines.slice() });
    });
    return grouped;
  }

  function withTimes(sections) {
    const lines = sections.flatMap(section => section.lines);
    const timed = timedLines && timedLines.length === lines.length ? timedLines : null;
    let cursor = 0;
    return sections.map(section => ({
      label: section.label,
      lines: section.lines.map(text => {
        const time = timed ? timed[cursor] : null;
        cursor += 1;
        return time ? { text, start: time.start, end: time.end } : { text };
      })
    }));
  }

  function chordAt(entries, time) {
    let found = -1;
    for (let i = 0; i < entries.length; i += 1) {
      const entry = entries[i];
      if (entry.start_s <= time && time < entry.end_s) found = i;
    }
    return found;
  }

  function renderLine(line, entries) {
    const row = document.createElement("div");
    row.className = "lyric-line";
    if (!entries.length || !Number.isFinite(line.start)) {
      row.textContent = line.text;
      return row;
    }
    const words = line.text.match(/\S+/g) || [line.text];
    const span = Math.max(line.end - line.start, 0.05);
    let previous = null;
    let chunk = null;
    words.forEach((word, index) => {
      const at = line.start + span * ((index + 0.12) / words.length);
      const chordIndex = chordAt(entries, at);
      const entry = chordIndex >= 0 ? entries[chordIndex] : null;
      const label = entry && entry.label !== "N.C." ? entry.label : null;
      const show = Boolean(label) && (index === 0 || label !== previous);
      if (!chunk || show) {
        chunk = document.createElement("span");
        chunk.className = "lyric-word" + (label ? "" : " plain");
        const chord = document.createElement(label ? "button" : "span");
        chord.className = "lyric-chord";
        if (label) {
          chord.type = "button";
          chord.textContent = label;
          chord.dataset.index = String(chordIndex);
          chord.title = "Jump to " + entry.start_s.toFixed(1) + "s";
          chord.addEventListener("click", () => {
            const player = document.getElementById("player");
            if (player) player.currentTime = entry.start_s;
          });
        } else {
          chord.textContent = "\u00a0";
          chord.setAttribute("aria-hidden", "true");
        }
        const text = document.createElement("span");
        text.className = "lyric-text";
        chunk.append(chord, text);
        row.appendChild(chunk);
      }
      const text = chunk.lastElementChild;
      text.appendChild(document.createTextNode((text.textContent ? " " : "") + word));
      if (label) previous = label;
      else if (entry && entry.label === "N.C.") previous = null;
    });
    return row;
  }

  function paint() {
    const text = input.value;
    if (!text) {
      display.className = "sheet";
      display.textContent = "";
      return;
    }
    const entries = window.chordEntriesForLyrics ? window.chordEntriesForLyrics() : [];
    const sections = withTimes(inferSections(stanzasOf(text)));
    const chorded = entries.length > 0 && sections.some(section =>
      section.lines.some(line => Number.isFinite(line.start)));
    display.className = "sheet" + (chorded ? " chorded" : "") +
      (sections.some(section => section.label) ? " sectioned" : "");
    display.replaceChildren();
    sections.forEach(section => {
      if (section.label) {
        const heading = document.createElement("div");
        heading.className = "lyric-section";
        heading.textContent = section.label;
        display.appendChild(heading);
      }
      section.lines.forEach(line => display.appendChild(renderLine(line, chorded ? entries : [])));
    });
    if (chorded) autoStatus.hidden = true;
  }

  window.paintChordsOnLyrics = paint;

  const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

  async function findLyrics(song, signal) {
    const response = await fetch("/api/private/songs/" + encodeURIComponent(song.id) + "/lyrics/find", {
      method: "POST", signal, credentials: "same-origin",
      headers: {"Content-Type": "application/json"}, body: "{}"
    });
    if (!response.ok) {
      let detail = "";
      try { detail = (await response.json()).detail || ""; } catch (_) {}
      const error = new Error(typeof detail === "string" ? detail : "");
      error.status = response.status;
      throw error;
    }
    return response.json();
  }

  function applyMetadata(song, data) {
    if (!data) return;
    const artist = data.artist == null ? song.artist || "" : data.artist;
    const track = data.track == null ? song.track || "" : data.track;
    if (artist === (song.artist || "") && track === (song.track || "")) return;
    song.artist = artist;
    song.track = track;
    window.dispatchEvent(new CustomEvent("singerist-song-metadata", {
      detail: { id: song.id, artist, track }
    }));
  }

  async function loadAutomatically(song) {
    if (!song.private_media || !UUID.test(String(song.id || ""))) return;
    const controller = new AbortController();
    search = controller;
    showLoading("lyrics");
    autoStatus.hidden = true;
    autoStatus.textContent = "";
    try {
      const data = await findLyrics(song, controller.signal);
      if (controller.signal.aborted || song !== current) return;
      applyMetadata(song, data);
      if (!data.found || !data.lyrics) {
        hideLoading();
        autoStatus.textContent = "No verified lyrics match found. Edit the lyrics below or upload a lyrics file.";
        autoStatus.hidden = false;
        tools.open = true;
        return;
      }
      // Provider timing data is ignored: only the plain words are saved.
      // Chord placement comes from aligning this text against the recording.
      show(data.lyrics, null);
      autoStatus.hidden = true;
      song.lyrics = data.lyrics;
      song.lrclib_id = data.lrclib_id ?? null;
      song.lyrics_source = data.source || null;
      showSource(data.source, false);
      if (window.alignLyricsAutomatically && !song.has_sheet) {
        window.alignLyricsAutomatically(song, data.lyrics);
      } else {
        hideLoading();
      }
    } catch (error) {
      if (controller.signal.aborted || song !== current) return;
      hideLoading();
      autoStatus.textContent = error && error.status && error.message
        ? error.message
        : "Could not check for lyrics. Edit the lyrics below or upload a lyrics file.";
      autoStatus.hidden = false;
      tools.open = true;
    } finally {
      if (search === controller) search = null;
    }
  }

  function plain(text) {
    return text.replace(/^\[(?:ar|al|ti|au|by|offset|length|re|ve|la):[^\]]*\][ \t]*\r?\n?/gim, "")
      .replace(/\[\d+:\d{2}(?:[.:]\d+)?\]|<\d+:\d{2}(?:[.:]\d+)?>/g, "").trim();
  }

  field("file").onchange = async event => {
    const song = current, file = event.target.files[0];
    if (!file) return;
    event.target.value = "";
    feedback.textContent = "";
    try {
      if (file.size > 256 * 1024) throw new Error();
      const text = await file.text();
      if (song !== current) return;
      if (/\0|\uFFFD/.test(text)) throw new Error();
      let words = text;
      if (/\.json$/i.test(file.name)) {
        // Singerist Karaoke exports one text field per line alongside timing data.
        const lines = JSON.parse(text);
        if (!Array.isArray(lines) || !lines.every(line => typeof line?.text === "string")) {
          throw new Error();
        }
        words = lines.map(line => line.text).join("\n");
      }
      const cleaned = plain(words);
      if (!cleaned) throw new Error();
      input.value = cleaned;
      input.focus();
    } catch {
      if (song === current) feedback.textContent = "Choose a UTF-8 TXT, LRC or Karaoke lyrics.json file up to 256 KB.";
    }
  };

  function show(text, timed) {
    timedLines = Array.isArray(timed) ? timed : null;
    input.value = text;
    paint();
    display.hidden = field("remove").hidden = !text;
    tools.querySelector("summary").textContent = text ? "Edit lyrics" : "Add lyrics";
    tools.open = false;
    feedback.textContent = "";
  }

  function busy(value) {
    ["apply", "remove", "input", "file"].forEach(name => field(name).disabled = value);
  }

  async function apply(text) {
    const song = current;
    busy(true);
    try {
      if (tools.dataset.save === "true") {
        const response = await fetch("/api/private/songs/" + encodeURIComponent(song.id) + "/lyrics", {
          method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify({text})
        });
        if (!response.ok) throw new Error();
        text = (await response.json()).lyrics;
        song.lyrics = text;
        song.lrclib_id = null;
        song.lyrics_source = null;
      }
      if (song === current) {
        show(text);
        clearSource();
      }
      if (song === current) {
        if (text && window.alignLyricsAutomatically) window.alignLyricsAutomatically(song, text);
        else if (!text && window.clearLyricsAlignment) window.clearLyricsAlignment(song);
      }
    } catch {
      if (song === current) feedback.textContent = "Could not save lyrics. Check your connection and sign-in, then retry.";
    } finally {
      if (song === current) busy(false);
    }
  }
  field("apply").onclick = () => {
    const text = plain(input.value);
    if (!text || new Blob([text]).size > 65536) feedback.textContent = "Enter lyrics up to 64 KB.";
    else apply(text);
  };
  field("remove").onclick = () => {
    if (confirm("Remove the separate lyrics for this song? Your chords will stay.")) apply("");
  };
  window.openLyrics = (song, parts) => {
    if (search) search.abort();
    if (window.suspendAlignment) window.suspendAlignment();
    hideLoading();
    current = song;
    busy(false);
    show(song.lyrics || "");
    autoStatus.hidden = true;
    clearSource();
    if (song.lyrics && song.lyrics.trim()) {
      showSource(song.lyrics_source, true);
      if (window.alignLyricsAutomatically) window.alignLyricsAutomatically(song, song.lyrics);
    } else if (song.private_media && UUID.test(String(song.id || ""))) {
      loadAutomatically(song);
    }
  };
})();
