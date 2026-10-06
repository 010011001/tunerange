/* WeddingSong UI. No bundler: plain DOM, fetch and an <audio> element. */
(function () {
  "use strict";

  var MAX = window.MAX_SEMITONES || 6;
  // A chunk with no text still needs a line beneath its chord, or the
  // chord drops onto the lyric row and runs into the word before it.
  var NBSP = String.fromCharCode(160);

  /* Key signatures, so the page can show the sharps or flats a musician would
     read before the first chord. Positive = sharps, negative = flats. */
  var MAJOR_SIG = {
    "Cb": -7, "Gb": -6, "Db": -5, "Ab": -4, "Eb": -3, "Bb": -2, "F": -1,
    "C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7
  };
  var MINOR_SIG = {
    "Ab": -7, "Eb": -6, "Bb": -5, "F": -4, "C": -3, "G": -2, "D": -1,
    "A": 0, "E": 1, "B": 2, "F#": 3, "C#": 4, "G#": 5, "D#": 6, "A#": 7
  };

  var el = function (id) { return document.getElementById(id); };
  var state = { songId: null, semitones: 0, entries: [], hasSheet: false };

  /* --- key widgets ----------------------------------------------------- */

  function signatureGlyphs(keyText) {
    if (!keyText) { return ""; }
    var parts = keyText.split(" ");
    var table = parts[1] === "minor" ? MINOR_SIG : MAJOR_SIG;
    var count = table[parts[0]];
    if (count === undefined || count === 0) { return "♮"; }   // natural
    var glyph = count > 0 ? "♯" : "♭";                   // sharp / flat
    return new Array(Math.abs(count) + 1).join(glyph);
  }

  function keyOptions() {
    var names = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"];
    var sharps = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
    var out = [];
    ["major", "minor"].forEach(function (mode) {
      var table = mode === "minor" ? MINOR_SIG : MAJOR_SIG;
      names.forEach(function (name, i) {
        if (table[name] !== undefined) { out.push(name + " " + mode); }
        if (sharps[i] !== name && table[sharps[i]] !== undefined) {
          out.push(sharps[i] + " " + mode);
        }
      });
    });
    return out;
  }

  function fillKeySelects() {
    var options = keyOptions();
    [el("key-select"), el("key-override")].forEach(function (select) {
      select.innerHTML = "";
      var blank = document.createElement("option");
      blank.value = "";
      blank.textContent = select.id === "key-override" ? "keep detected" : "original key";
      select.appendChild(blank);
      options.forEach(function (label) {
        var o = document.createElement("option");
        o.value = label;
        o.textContent = label;
        select.appendChild(o);
      });
    });
  }

  /* --- panels ---------------------------------------------------------- */

  function show(panel) {
    ["empty-panel", "result-panel"].forEach(function (id) {
      el(id).hidden = id !== panel;
    });
  }

  function fail(id, message) {
    var node = el(id);
    node.textContent = message;
    node.hidden = false;
  }

  function readError(response) {
    return response.json()
      .then(function (body) { return body.detail || "Something went wrong."; })
      .catch(function () { return "Something went wrong (" + response.status + ")."; });
  }

  /* --- results --------------------------------------------------------- */

  function loadSong(songId) {
    state.songId = songId;
    state.semitones = 0;
    // Clear what the last song left behind before anything slow happens, so
    // its chords can never sit under this song's title, and its pasted text
    // can never be saved over this song's sheet.
    state.hasSheet = false;
    el("chord-sheet").innerHTML = "";
    el("chord-sheet").hidden = true;
    el("sheet-error").hidden = true;
    el("sheet-text").value = "";
    el("sheet-status").textContent = "";
    fetch("/api/songs/" + songId).then(function (r) { return r.json(); }).then(function (song) {
      if (state.songId !== songId) { return; }        // another song was opened since
      el("song-title").textContent = song.title;
      el("detected-key").textContent = song.detected_key || "nothing";
      el("key-confidence").textContent = song.key_confidence
        ? " (" + Math.round(song.key_confidence * 100) + "% sure)"
        : "";
      el("key-override").value = song.key_override || "";
      el("key-select").value = "";
      el("semitone-readout").textContent = "0";
      show("result-panel");
      renderChart(song.chart, song.effective_key);
      // Only offer to correct the key when detection was unsure; at high
      // confidence this control is a trap, not a help.
      el("override-reveal").hidden = !(song.key_confidence !== null
                                       && song.key_confidence < 0.75);
      el("override-wrap").hidden = true;
      el("sheet-status").textContent = "";
      loadSheet({});
      loadAudio(0);
    });
  }

  function fetchChart(params) {
    var query = new URLSearchParams(params).toString();
    fetch("/api/songs/" + state.songId + "/chords?" + query)
      .then(function (r) { return r.json(); })
      .then(function (chart) {
        state.semitones = chart.semitones;
        el("semitone-readout").textContent =
          (chart.semitones > 0 ? "+" : "") + chart.semitones;
        el("key-select").value = chart.target_key || "";
        renderChart(chart, chart.target_key);
        if (state.hasSheet) { loadSheet(currentKeyParams()); }
        if (chart.audio_available) { loadAudio(chart.semitones); }
      });
  }

  function renderChart(chart, keyText) {
    el("key-now").textContent = keyText || "key unknown";
    el("key-signature").textContent = signatureGlyphs(keyText);

    var from = el("key-from");
    from.textContent = chart.semitones ? "shifted " +
      (chart.semitones > 0 ? "up " : "down ") + Math.abs(chart.semitones) +
      (Math.abs(chart.semitones) === 1 ? " semitone" : " semitones") : "";

    var warning = el("audio-warning");
    warning.hidden = !chart.audio_warning;
    warning.textContent = chart.audio_warning || "";

    var note = el("chart-note");
    note.hidden = !chart.note;
    note.textContent = chart.note || "";

    state.entries = chart.entries || [];
    var chartEl = el("chord-chart");
    chartEl.innerHTML = "";
    state.entries.forEach(function (entry, i) {
      var span = document.createElement("button");
      span.type = "button";
      span.className = "chord" + (entry.label === "N.C." ? " nc" : "");
      span.textContent = entry.label;
      span.dataset.index = i;
      span.title = "Jump to " + entry.start_s.toFixed(1) + "s";
      span.addEventListener("click", function () {
        el("player").currentTime = entry.start_s;
      });
      chartEl.appendChild(span);
    });
  }

  function loadAudio(semitones) {
    var player = el("player");
    var wasPlaying = !player.paused && player.currentTime > 0;
    var at = player.currentTime;
    player.src = "/api/songs/" + state.songId + "/audio?semitones=" + semitones;
    player.load();
    player.addEventListener("loadedmetadata", function once() {
      player.removeEventListener("loadedmetadata", once);
      if (at) { player.currentTime = at; }
      if (wasPlaying) { player.play().catch(function () {}); }
    });
  }

  /* --- the song list ---------------------------------------------------- */

  function listSongs() {
    fetch("/api/songs").then(function (r) { return r.json(); }).then(function (d) {
      // The page is the set list: only songs given a set position appear,
      // in the order the API returns them, which is that position.
      var ready = (d.songs || []).filter(function (s) {
        return s.status === "ready" && typeof s.position === "number";
      });
      var wrap = el("song-list");
      var ul = el("song-list-items");
      ul.innerHTML = "";
      ready.forEach(function (s) {
        var li = document.createElement("li");
        var button = document.createElement("button");
        button.type = "button";
        var key = document.createElement("span");
        key.className = "song-key";
        key.textContent = s.key_override || s.detected_key || "?";
        var name = document.createElement("span");
        name.className = "song-name";
        name.textContent = s.title;
        button.appendChild(key);
        button.appendChild(name);
        button.addEventListener("click", function () { loadSong(s.id); });
        li.appendChild(button);
        ul.appendChild(li);
      });
      wrap.hidden = ready.length === 0;
      // Nothing on the page can add a song, so say why the list is empty
      // rather than leave a page that looks like it failed to load.
      el("song-list-empty").hidden = ready.length !== 0;
      el("empty-error").hidden = true;
    }).catch(function () {
      fail("empty-error", "Could not load the songs. Reload the page to try again.");
    });
  }

  /* --- the chord sheet -------------------------------------------------- */

  function currentKeyParams() {
    var chosen = el("key-select").value;
    return chosen ? { target_key: chosen } : { semitones: state.semitones || 0 };
  }

  function renderSheet(sheet) {
    var host = el("chord-sheet");
    host.innerHTML = "";
    (sheet.rows || []).forEach(function (row) {
      var div = document.createElement("div");
      div.className = "sheet-row " + row.kind;
      row.chunks.forEach(function (chunk) {
        var span = document.createElement("span");
        span.className = "chunk" + (chunk.chord ? "" : " plain");
        var b = document.createElement("b");
        b.textContent = chunk.chord || NBSP;
        span.appendChild(b);
        // A chunk with no text - a chord past the end of its line, or a
        // chord-only row - still needs a text line beneath it, or the chord
        // drops onto the lyric row and runs into the word before it.
        span.appendChild(document.createTextNode(chunk.text || NBSP));
        div.appendChild(span);
      });
      host.appendChild(div);
    });
    host.hidden = false;
    el("chord-chart").hidden = true;
  }

  function loadSheet(params) {
    // A slow answer for an earlier song or key must not draw over a newer one.
    var mine = state.sheetRequest = (state.sheetRequest || 0) + 1;
    var query = new URLSearchParams(params || {}).toString();
    return fetch("/api/songs/" + state.songId + "/sheet?" + query)
      .then(function (r) {
        if (r.status === 404) { return null; }          // this song has no sheet
        if (!r.ok) { throw new Error("sheet " + r.status); }
        return r.json();
      })
      .then(function (sheet) {
        if (mine !== state.sheetRequest) { return null; }
        el("sheet-error").hidden = true;
        if (sheet) {
          state.hasSheet = true;
          renderSheet(sheet);
        } else {
          state.hasSheet = false;
          el("chord-sheet").hidden = true;
          el("chord-chart").hidden = false;
        }
        return sheet;
      })
      .catch(function () {
        if (mine !== state.sheetRequest) { return; }
        state.hasSheet = false;
        el("chord-sheet").innerHTML = "";
        el("chord-sheet").hidden = true;
        el("chord-chart").hidden = false;
        fail("sheet-error", "The chord sheet did not load. Reload the page to try again.");
      });
  }

  function saveSheet() {
    if (state.hasSheet &&
        !window.confirm("This song already has a chord sheet. Replace it?")) {
      return;
    }
    el("sheet-status").textContent = "Saving…";
    fetch("/api/songs/" + state.songId + "/sheet", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: el("sheet-text").value })
    }).then(function (r) {
      if (!r.ok) { return readError(r).then(function (m) { throw new Error(m); }); }
      return r.json();
    }).then(function (body) {
      if (body.chord_lines === 0) {
        el("sheet-status").textContent = "Saved, but no line was read as chords, so " +
          "nothing will change key. A chord line holds only chord names, like " +
          "C  Am  F#m7.";
        loadSheet(currentKeyParams());
        return;
      }
      var notes = [];
      if (body.sheet_only.length) {
        notes.push("not heard in the audio: " + body.sheet_only.join(", "));
      }
      if (body.detected_only.length) {
        notes.push("heard but not in the sheet: " + body.detected_only.join(", "));
      }
      el("sheet-status").textContent = notes.length
        ? "Saved. " + notes.join("; ")
        : "Saved. Every chord matches the audio.";
      el("sheet-paste").open = false;
      el("sheet-text").value = "";
      loadSheet(currentKeyParams());
    }).catch(function (err) {
      el("sheet-status").textContent = err.message;
    });
  }

  /* --- playback sync --------------------------------------------------- */

  function highlightCurrent() {
    var now = el("player").currentTime;
    var active = -1;
    for (var i = 0; i < state.entries.length; i += 1) {
      if (state.entries[i].start_s <= now && now < state.entries[i].end_s) {
        active = i;
        break;
      }
    }
    var chords = el("chord-chart").children;
    for (var j = 0; j < chords.length; j += 1) {
      chords[j].classList.toggle("current", j === active);
    }
  }

  /* --- wiring ---------------------------------------------------------- */

  function init() {
    fillKeySelects();

    el("key-select").addEventListener("change", function (e) {
      if (e.target.value) { fetchChart({ target_key: e.target.value }); }
      else { fetchChart({ semitones: 0 }); }
    });

    el("key-override").addEventListener("change", function (e) {
      fetch("/api/songs/" + state.songId, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key_override: e.target.value || null })
      }).then(function () { loadSong(state.songId); });
    });

    Array.prototype.forEach.call(
      el("semitone-control").querySelectorAll("button"),
      function (button) {
        button.addEventListener("click", function () {
          var next = state.semitones + Number(button.dataset.step);
          if (Math.abs(next) > MAX) { return; }
          fetchChart({ semitones: next });
        });
      }
    );

    el("sheet-save").addEventListener("click", saveSheet);
    el("override-reveal").addEventListener("click", function () {
      el("override-wrap").hidden = !el("override-wrap").hidden;
    });

    el("reset-key").addEventListener("click", function () { fetchChart({ semitones: 0 }); });
    el("start-over").addEventListener("click", function () {
      show("empty-panel");
      el("player").pause();
      listSongs();
    });

    listSongs();

    el("player").addEventListener("timeupdate", highlightCurrent);
  }

  document.addEventListener("DOMContentLoaded", init);
}());
