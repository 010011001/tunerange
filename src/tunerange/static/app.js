/* Singerist UI. No bundler: plain DOM, fetch and an <audio> element. */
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
  var state = { songId: null, semitones: 0, entries: [], hasSheet: false,
                artist: "", keyText: "", duration: 0, dragging: false,
                hasAudio: false, transposing: false, audioFailed: false,
                audioQueued: false, audioQueuedMessage: "",
                drums: true, drumless: false, vocals: true, instrumental: false };

  // A key nobody has played yet is rendered on the server first. Saved keys
  // come back at once, so the transposing state waits this long before it
  // shows, and never flashes for them.
  var SHOW_TRANSPOSING_AFTER_MS = 300;
  // Tapping through keys (+, +, +) asks only for the one you stop on, so the
  // server does not queue a render for every key along the way.
  var KEY_SETTLE_MS = 600;

  // A heading such as "[Verse 1]" or "Chorus:" - the same rule as the server's.
  var SECTION = /^\s*(?:\[(.*)\]|([A-Za-z][A-Za-z0-9 ]{0,24}):)\s*$/;

  /* Titles are stored "Song — Artist"; the page shows the two apart. */
  function splitTitle(title) {
    var at = (title || "").indexOf(" \u2014 ");
    return at < 0 ? { name: title || "", artist: "" }
                  : { name: title.slice(0, at), artist: title.slice(at + 3) };
  }

  /* Structured metadata (cleaned artist/track) wins over the raw title. */
  function songParts(song) {
    var parts = splitTitle(song.title);
    if (song.track) { parts.name = song.track; }
    if (song.artist) { parts.artist = song.artist; }
    return parts;
  }

  function formatTime(seconds) {
    var s = isFinite(seconds) && seconds > 0 ? Math.floor(seconds) : 0;
    var rest = s % 60;
    return Math.floor(s / 60) + ":" + (rest < 10 ? "0" : "") + rest;
  }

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

  /* Only the keys of the song's own kind. A major song offered "A minor"
     would label itself A minor while handing out A major chords: the sound
     is right and the name is wrong, which is the one thing a singer tells
     their musicians. */
  function keyOptions(mode) {
    var names = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"];
    var sharps = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
    var out = [];
    ["major", "minor"].forEach(function (thisMode) {
      if (mode && thisMode !== mode) { return; }
      var table = thisMode === "minor" ? MINOR_SIG : MAJOR_SIG;
      names.forEach(function (name, i) {
        if (table[name] !== undefined) { out.push(name + " " + thisMode); }
        if (sharps[i] !== name && table[sharps[i]] !== undefined) {
          out.push(sharps[i] + " " + thisMode);
        }
      });
    });
    return out;
  }

  function fillKeySelect(mode) {
    var select = el("key-select");
    var chosen = select.value;
    select.innerHTML = "";
    var blank = document.createElement("option");
    blank.value = "";
    blank.textContent = "original key";
    select.appendChild(blank);
    keyOptions(mode).forEach(function (label) {
      var o = document.createElement("option");
      o.value = label;
      o.textContent = label;
      select.appendChild(o);
    });
    select.value = chosen;                    // "" when the old key is gone
  }

  /* --- the web address --------------------------------------------------
     Everything used to live at one address, so the back button left the app,
     a reload lost the song and the key, and nothing could be bookmarked or
     shared. The song and key now live in the address after the "#", which
     needs no change on the server. */

  function readAddress() {
    var hash = window.location.hash.replace(/^#/, "");
    var found = /^\/song\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\?|$)/i.exec(hash);
    if (!found) { return null; }
    var at = hash.indexOf("?");
    var params = new URLSearchParams(at < 0 ? "" : hash.slice(at + 1));
    var nudge = Number(params.get("nudge"));
    return {
      songId: found[1].toLowerCase(),
      key: params.get("key") || "",
      nudge: params.get("nudge") !== null && isFinite(nudge) ? nudge : null,
      drums: params.get("drums") !== "off",
      vocals: params.get("vocals") !== "off"
    };
  }

  function addressNow() {
    if (!state.songId) { return "#/"; }
    var parts = [];
    if (el("key-select").value) {
      parts.push("key=" + encodeURIComponent(el("key-select").value));
    } else if (state.semitones) {
      parts.push("nudge=" + state.semitones);
    }
    if (!state.vocals) { parts.push("vocals=off"); }
    if (!state.drums) { parts.push("drums=off"); }
    return "#/song/" + state.songId + (parts.length ? "?" + parts.join("&") : "");
  }

  /* Opening or leaving a song is a step you can go back from; trying keys
     within one song is not, or back would walk through every key you tried. */
  function writeAddress(replace) {
    var hash = addressNow();
    if (window.location.hash === hash) { return; }
    if (replace) { window.history.replaceState(null, "", hash); }
    else { window.history.pushState(null, "", hash); }
  }

  var recorder;

  function applyAddress() {
    recorder.stop();
    var want = readAddress();
    if (!want) {
      state.songId = null;
      el("player").pause();
      show("empty-panel");
      listSongs();
      return;
    }
    if (want.songId !== state.songId) { loadSong(want.songId, want); return; }
    // Drums can only be turned off where there is a drumless version.
    var drumsChanged = state.drumless && want.drums !== state.drums;
    var vocalsChanged = state.instrumental && want.vocals !== state.vocals;
    if (drumsChanged) { state.drums = want.drums; }
    if (vocalsChanged) { state.vocals = want.vocals; }
    showMix();
    if (want.key && want.key !== el("key-select").value) {
      fetchChart({ target_key: want.key });
    } else if (want.nudge !== null && want.nudge !== state.semitones) {
      fetchChart({ semitones: want.nudge });
    } else if (drumsChanged || vocalsChanged) {
      loadAudio(state.semitones);
    }
  }

  /* --- panels ---------------------------------------------------------- */

  function show(panel) {
    ["empty-panel", "result-panel"].forEach(function (id) {
      el(id).hidden = id !== panel;
    });
    document.body.dataset.view = panel === "result-panel" ? "song" : "home";
    window.scrollTo(0, 0);
  }

  /* A button that looks pressable but does nothing reads as a broken app. */
  function updateNudgeButtons() {
    var up = el("semitone-control").querySelector("button[data-step='1']");
    var down = el("semitone-control").querySelector("button[data-step='-1']");
    up.disabled = state.semitones >= MAX;
    down.disabled = state.semitones <= -MAX;
  }

  function fail(id, message) {
    var node = el(id);
    node.textContent = message;
    node.hidden = false;
  }

  /* --- results --------------------------------------------------------- */

  function loadSong(songId, want) {
    want = want || {};
    if (window.suspendAlignment) { window.suspendAlignment(); }
    if (window.lyricsLoader) { window.lyricsLoader.hide(); }
    state.songId = songId;
    state.semitones = 0;
    // A song opens at its start, paused - never at the place the last song
    // had reached, which the player still holds until the new audio loads.
    state.resume = { at: 0, playing: false };
    // Every song opens with its drums: only some are played without them.
    // A link that says otherwise is honoured once the song says it can be.
    state.drums = want.drums !== false;
    state.drumless = false;
    state.vocals = want.vocals !== false;
    state.instrumental = false;
    showMix();
    // Clear what the last song left behind before anything slow happens, so
    // its chords can never sit under this song's title.
    state.hasSheet = false;
    // Clearing the sheet is not enough on a slow connection: a reply still on
    // its way for the song we just left would simply draw itself back in, and
    // the new song's title would then appear above the wrong chords. Disown
    // those replies by moving the counter they are checked against.
    state.sheetRequest = (state.sheetRequest || 0) + 1;
    el("chord-sheet").innerHTML = "";
    el("chord-sheet").removeAttribute("data-aligned");
    el("chord-sheet").hidden = true;
    el("sheet-error").hidden = true;
    fetch("/api/songs/" + songId).then(requireSession).then(function (r) {
      if (!r.ok) { throw new Error("song " + r.status); }
      return r.json();
    }).then(function (song) {
      if (state.songId !== songId) { return; }        // another song was opened since
      var parts = songParts(song);
      el("song-title").textContent = parts.name;
      el("song-artist").textContent = parts.artist;
      el("player-title").textContent = parts.name;
      state.artist = parts.artist;
      state.privateMedia = Boolean(song.private_media);
      state.duration = song.duration_s || 0;
      if (window.openAlignment) { window.openAlignment(song); }
      window.openLyrics(song, parts);
      state.hasAudio = Boolean(song.duration_s);    // set exactly when there is a file
      state.drumless = Boolean(song.drumless);
      state.instrumental = Boolean(song.instrumental);
      var vocalsRefused = !state.vocals && !state.instrumental;
      if (vocalsRefused) { state.vocals = true; }
      var refused = !state.drums && !state.drumless;
      if (refused) { state.drums = true; }     // a link to a version that is not there
      showMix();
      resetPlayer();
      fillKeySelect((song.effective_key || "").split(" ")[1] || null);
      el("key-select").value = "";
      el("semitone-readout").textContent = "0";
      show("result-panel");
      renderChart(song.chart, song.effective_key);
      if (want.key) {
        el("key-select").value = want.key;
        fetchChart({ target_key: want.key });
      } else if (want.nudge) {
        fetchChart({ semitones: want.nudge });
      } else {
        updateNudgeButtons();
        loadSheet({});
        loadAudio(0);
      }
      if (refused || vocalsRefused) { writeAddress(true); }
      else if (!want.fromAddress) { writeAddress(false); }
    }).catch(function () {
      // A link to a song that is gone, or the server unreachable.
      state.songId = null;
      show("empty-panel");
      listSongs();
    });
  }

  function fetchChart(params) {
    var query = new URLSearchParams(params).toString();
    fetch("/api/songs/" + state.songId + "/chords?" + query)
      .then(requireSession).then(function (r) { if (!r.ok) { throw new Error("chart " + r.status); } return r.json(); })
      .then(function (chart) {
        state.semitones = chart.semitones;
        el("semitone-readout").textContent =
          (chart.semitones > 0 ? "+" : "") + chart.semitones;
        el("key-select").value = chart.target_key || "";
        renderChart(chart, chart.target_key);
        updateNudgeButtons();
        writeAddress(true);
        loadSheet(currentKeyParams());
        if (chart.audio_available) { loadAudio(chart.semitones, KEY_SETTLE_MS); }
      });
  }

  function renderChart(chart, keyText) {
    el("key-now").textContent = keyText || "key unknown";
    el("key-signature").textContent = signatureGlyphs(keyText);
    state.keyText = keyText || "";
    describePlayer();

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
    if (window.paintChordsOnLyrics) window.paintChordsOnLyrics();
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

  /* Ask for the audio in this key now, not when play is pressed: a new key
     is rendered on the server, and the player shows it transposing until the
     file arrives. Only the newest request may finish the job. */
  function loadAudio(semitones, settleMs) {
    recorder.reset();
    var player = el("player");
    var mine = state.audioRequest = (state.audioRequest || 0) + 1;
    clearTimeout(state.audioTimer);
    clearTimeout(state.transposeTimer);
    setTransposing(false);
    state.audioFailed = false;
    state.audioQueued = false;
    state.audioQueuedMessage = "";
    if (!state.hasAudio) { describePlayer(); return; }
    state.audioTimer = setTimeout(function () {
      if (mine !== state.audioRequest) { return; }
      // Where to pick up once the new audio is ready. While a load is still
      // on its way the player reads paused at 0:00, so a change made then
      // keeps the place the first one noted.
      if (!state.resume) {
        state.resume = { at: player.currentTime,
                         playing: !player.paused && player.currentTime > 0 };
      }
      state.transposeTimer = setTimeout(function () {
        if (mine === state.audioRequest) { setTransposing(true); }
      }, SHOW_TRANSPOSING_AFTER_MS);
      function startAudio() {
      if (mine !== state.audioRequest) return;
      player.crossOrigin = state.privateMedia ? "anonymous" : null;
      player.src = "/api/songs/" + state.songId + "/audio?semitones=" + semitones +
                   (state.drums ? "" : "&drums=off") +
                   (state.vocals ? "" : "&vocals=off");
      player.load();
      player.addEventListener("loadedmetadata", function once() {
        player.removeEventListener("loadedmetadata", once);
        if (mine !== state.audioRequest) { return; }
        clearTimeout(state.transposeTimer);
        state.audioQueued = false;
        state.audioQueuedMessage = "";
        setTransposing(false);
        var resume = state.resume;
        state.resume = null;
        if (resume && resume.at) { player.currentTime = resume.at; }
        if (resume && resume.playing) { player.play().catch(function () {}); }
      });
      }
      if (state.privateMedia && (semitones || !state.vocals) && window.preparePrivateAudio) {
        setTransposing(true);
        window.preparePrivateAudio(state.songId, semitones,
          () => mine === state.audioRequest, state.vocals ? "on" : "off",
          function (status, message) {
            if (mine !== state.audioRequest) { return; }
            state.audioQueued = status === "queued";
            state.audioQueuedMessage = state.audioQueued ? (message || "") : "";
            describePlayer();
          })
          .then(startAudio).catch(function (err) {
          if (mine === state.audioRequest) {
            state.audioQueued = false;
            state.audioQueuedMessage = "";
            audioFailed(); setSub(err.message || "Could not prepare audio.");
          }
        });
      } else { startAudio(); }
    }, settleMs || 0);
  }

  function setTransposing(on) {
    state.transposing = on;
    el("player-bar").classList.toggle("transposing", on);
    describePlayer();
  }

  function audioFailed() {
    clearTimeout(state.transposeTimer);
    state.audioFailed = true;
    setTransposing(false);
    el("player-bar").classList.remove("loading");
    showPlaying();
  }

  // Mix switches keep the current key, playback position and sheet.
  function showMix() {
    var vocals = el("vocals-switch");
    vocals.hidden = !state.instrumental;
    vocals.setAttribute("aria-checked", String(state.vocals));
    var button = el("drums-switch");
    button.disabled = !state.drumless;
    button.setAttribute("aria-checked", state.drums ? "true" : "false");
    button.title = state.drumless ? "" : "No drumless version yet";
  }

  function toggleMix(part) {
    state[part] = !state[part];
    showMix();
    writeAddress(true);
    loadAudio(state.semitones);       // keeps the place and the playing state
  }

  /* --- the player ------------------------------------------------------- */

  function setSub(text) { el("player-sub-text").textContent = text; }

  function describePlayer() {
    var key = state.keyText || "this key";
    var without = state.drums ? "" : " without drums";
    el("play-button").disabled = !state.hasAudio;
    if (!state.hasAudio) { setSub("No audio for this song"); return; }
    if (state.transposing) {
      if (state.audioQueued) {
        setSub(state.audioQueuedMessage ||
               "There's a high volume of requests at the moment. Please wait — " +
               "your audio is in the queue and will start automatically.");
      }
      else if (!state.semitones && state.vocals) { setSub("Loading the audio\u2026"); }
      else if (!state.vocals) {
        setSub("Preparing " + (state.semitones ? key + " " : "") + "instrumental" +
               (state.drums ? "" : " without drums") + "\u2026");
      }
      else if (state.drums) { setSub("Transposing to " + key + "\u2026"); }
      else { setSub("Preparing " + key + without + "\u2026"); }
      return;
    }
    if (state.audioFailed) {
      setSub("Could not prepare the audio in " + key + without + ". Tap play to try again.");
      return;
    }
    var bits = [];
    if (state.artist) { bits.push(state.artist); }
    if (state.keyText) { bits.push("in " + state.keyText); }
    if (!state.vocals) { bits.push("instrumental"); }
    if (!state.drums) { bits.push("no drums"); }
    setSub(bits.join(" \u00b7 ") || NBSP);
  }

  function showPlaying() {
    var player = el("player");
    el("player-bar").classList.toggle("playing", !player.paused);
    el("play-button").setAttribute("aria-label", player.paused ? "Play" : "Pause");
  }

  function showProgress() {
    var player = el("player");
    var seek = el("seek");
    var total = isFinite(player.duration) && player.duration > 0 ? player.duration
                                                                 : state.duration;
    seek.max = total || 0;
    if (!state.dragging) {
      seek.value = player.currentTime;
      el("time-now").textContent = formatTime(player.currentTime);
    }
    el("time-total").textContent = formatTime(total);
    seek.style.setProperty("--progress",
                           (total ? (Number(seek.value) / total) * 100 : 0) + "%");
  }

  function stopWaiting() {
    el("player-bar").classList.remove("loading");
    describePlayer();
  }

  function resetPlayer() {
    var player = el("player");
    player.pause();
    stopWaiting();
    state.dragging = false;
    el("seek").value = 0;
    el("time-now").textContent = "0:00";
    showPlaying();
    showProgress();
  }

  function togglePlay() {
    var player = el("player");
    if (!player.paused) {
      player.pause();
      showPlaying();          // at once, not when the pause event comes round
      return;
    }
    if (state.audioFailed) {             // try that key again
      loadAudio(state.semitones);
    }
    el("player-bar").classList.add("loading");
    recorder.resumeAudio();
    player.play().catch(function () {
      stopWaiting();
      showPlaying();
    });
    showPlaying();            // the tap shows at once; the ring covers buffering
  }

  function wirePlayer() {
    var player = el("player");
    var seek = el("seek");
    el("play-button").addEventListener("click", togglePlay);
    player.addEventListener("playing", function () { stopWaiting(); showPlaying(); });
    player.addEventListener("pause", function () { stopWaiting(); showPlaying(); });
    player.addEventListener("ended", showPlaying);
    player.addEventListener("waiting", function () {
      el("player-bar").classList.add("loading");
    });
    player.addEventListener("error", function () {
      if (player.getAttribute("src")) { audioFailed(); }
    });
    player.addEventListener("timeupdate", showProgress);
    player.addEventListener("durationchange", showProgress);
    player.addEventListener("loadedmetadata", showProgress);
    seek.addEventListener("input", function () {
      state.dragging = true;
      el("time-now").textContent = formatTime(Number(seek.value));
      var total = Number(seek.max) || 0;
      seek.style.setProperty("--progress",
                             (total ? (Number(seek.value) / total) * 100 : 0) + "%");
    });
    seek.addEventListener("change", function () {
      player.currentTime = Number(seek.value);
      state.dragging = false;
    });
  }

  /* --- the song list ---------------------------------------------------- */

  var librarySongs = [];
  var libraryRequest = 0;
  var libraryLoaded = false;

  function searchText(value) {
    return String(value || "").toLowerCase().replace(/♯/g, "#").replace(/♭/g, "b").trim();
  }

  function renderLibrary() {
    var query = searchText(el("song-search").value);
    var matches = librarySongs.filter(function (s) {
      var key = s.key_override || s.detected_key || "";
      var parts = songParts(s);
      var text = searchText(s.title + " " + parts.name + " " + parts.artist + " " + key);
      return text.indexOf(query) !== -1;
    });
    var ul = el("song-list-items");
    ul.innerHTML = "";
    matches.forEach(function (s) {
      var li = document.createElement("li");
      var button = document.createElement("button");
      button.type = "button";
      var parts = songParts(s);
      var icon = document.createElement("span");
      icon.className = "library-song-icon";
      icon.setAttribute("aria-hidden", "true");
      icon.innerHTML = '<svg viewBox="0 0 24 24"><path d="M9 18V6l11-2v12M9 18a3 3 0 1 1-3-3c1.7 0 3 1.3 3 3Zm11-2a3 3 0 1 1-3-3c1.7 0 3 1.3 3 3ZM9 9l11-2"/></svg>';
      var text = document.createElement("span");
      text.className = "song-text";
      var name = document.createElement("span");
      name.className = "song-name";
      name.textContent = parts.name;
      text.appendChild(name);
      if (parts.artist) {
        var by = document.createElement("span");
        by.className = "song-by";
        by.textContent = parts.artist;
        text.appendChild(by);
      }
      var meta = document.createElement("span");
      meta.className = "library-song-meta";
      var key = document.createElement("span");
      key.className = "song-key";
      key.textContent = s.key_override || s.detected_key || "Key unknown";
      meta.appendChild(key);
      if (s.duration_s > 0) {
        var time = document.createElement("span");
        time.className = "library-duration";
        time.textContent = formatTime(s.duration_s);
        meta.appendChild(time);
      }
      var arrow = document.createElement("span");
      arrow.className = "library-song-arrow";
      arrow.setAttribute("aria-hidden", "true");
      arrow.innerHTML = '<svg viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></svg>';
      button.appendChild(icon);
      button.appendChild(text);
      button.appendChild(meta);
      button.appendChild(arrow);
      button.addEventListener("click", function () { loadSong(s.id); });
      li.appendChild(button);
      if (document.body.dataset.privateEnabled === "1" && window.deletePrivateSong) {
        var remove = document.createElement("button");
        remove.type="button";remove.className="private-delete";remove.textContent="Delete";
        remove.setAttribute("aria-label","Delete " + parts.name);
        remove.addEventListener("click", function () { window.deletePrivateSong(s.id, parts.name).then(function (deleted) { if (deleted) listSongs(); }); });
        li.appendChild(remove);
      }
      ul.appendChild(li);
    });
    el("song-list").hidden = matches.length === 0;
    el("song-list-empty").hidden = librarySongs.length !== 0;
    el("song-search-empty").hidden = librarySongs.length === 0 || matches.length !== 0;
    el("clear-search").hidden = !el("song-search").value;
    var total = librarySongs.length;
    el("song-count").textContent = query ? matches.length + " of " + total + " songs"
      : total + (total === 1 ? " song" : " songs");
  }

  function listSongs() {
    var request = ++libraryRequest;
    el("empty-error").hidden = true;
    el("retry-library").hidden = true;
    if (!libraryLoaded) {
      el("library-loading").hidden = false;
      el("song-count").textContent = "Loading songs…";
    }
    fetch("/api/songs").then(requireSession).then(function (r) {
      if (!r.ok) { throw new Error("library " + r.status); }
      return r.json();
    }).then(function (d) {
      if (request !== libraryRequest) { return; }
      // The API returns only this account’s songs.
      librarySongs = (d.songs || []).filter(function (s) {
        return s.status === "ready";
      });
      libraryLoaded = true;
      el("song-search").disabled = false;
      el("library-loading").hidden = true;
      renderLibrary();
    }).catch(function () {
      if (request !== libraryRequest) { return; }
      el("library-loading").hidden = true;
      if (!libraryLoaded) { el("song-count").textContent = "Unavailable"; }
      fail("empty-error", "Could not load the songs. Please try again.");
      el("retry-library").hidden = false;
    });
  }

  function wireLibrary() {
    el("song-search").addEventListener("input", function () {
      if (libraryLoaded) { renderLibrary(); }
    });
    el("clear-search").addEventListener("click", function () {
      el("song-search").value = "";
      renderLibrary();
      el("song-search").focus();
    });
    el("browse-songs").addEventListener("click", function () {
      el("library-heading").scrollIntoView({block: "start", behavior: "auto"});
      if (!el("song-search").disabled) { el("song-search").focus({preventScroll: true}); }
    });
    el("retry-library").addEventListener("click", listSongs);
  }

  /* --- the chord sheet -------------------------------------------------- */

  function currentKeyParams() {
    var chosen = el("key-select").value;
    return chosen ? { target_key: chosen } : { semitones: state.semitones || 0 };
  }

  window.refreshAlignedSheet = function (songId) {
    if (state.songId === songId) { return loadSheet(currentKeyParams()); }
  };

  function renderSheet(sheet) {
    var host = el("chord-sheet");
    host.innerHTML = "";
    (sheet.rows || []).forEach(function (row) {
      var div = document.createElement("div");
      var only = row.chunks.length === 1 && !row.chunks[0].chord ? row.chunks[0].text : null;
      var heading = only === null ? null : SECTION.exec(only);
      if (heading) {
        div.className = "sheet-row section";
        div.textContent = (heading[1] || heading[2]).trim();
        host.appendChild(div);
        return;
      }
      div.className = "sheet-row " + row.kind;
      row.chunks.forEach(function (chunk) {
        var span = document.createElement("span");
        span.className = "chunk" + (chunk.chord ? "" : " plain");
        var b = document.createElement("b");
        b.textContent = chunk.chord || NBSP;
        span.appendChild(b);
        // In a lyric row, a chunk with no text - a chord past the end of its
        // line - still needs a text line beneath it, or the chord drops onto
        // the lyric row and runs into the word before it. A chord-only row has
        // no lyric row to drop onto, and an empty line there is only a gap.
        if (row.kind !== "chords") {
          span.appendChild(document.createTextNode(chunk.text || NBSP));
        }
        div.appendChild(span);
      });
      host.appendChild(div);
    });
    // Only a real sheet containing positioned chords and words is aligned.
    // A bare chord sequence must never be assigned to plain lyrics by index.
    host.dataset.aligned = String(sheet.rows.some(function (row) {
      return row.kind === "lyric" &&
        row.chunks.some(function (chunk) { return chunk.text && chunk.text.trim(); }) &&
        row.chunks.some(function (chunk) { return chunk.chord && chunk.chord !== "N.C."; });
    }));
    host.hidden = false;
    el("chord-chart").hidden = sheet.rows.some(function (row) {
      return row.chunks.some(function (chunk) { return chunk.chord && chunk.chord !== "N.C."; });
    });
  }

  function loadSheet(params) {
    // A slow answer for an earlier song or key must not draw over a newer one.
    var mine = state.sheetRequest = (state.sheetRequest || 0) + 1;
    var query = new URLSearchParams(params || {}).toString();
    return fetch("/api/songs/" + state.songId + "/sheet?" + query)
      .then(requireSession).then(function (r) {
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
    var grid = el("chord-chart");
    var chords = grid.children;
    var next = chords[active];
    if (next && !next.classList.contains("current") && grid.scrollHeight > grid.clientHeight) {
      var offset = next.getBoundingClientRect().top - grid.getBoundingClientRect().top;
      if (offset < 0 || offset + next.offsetHeight > grid.clientHeight) {
        grid.scrollTop += offset - (grid.clientHeight - next.offsetHeight) / 2;
      }
    }
    for (var j = 0; j < chords.length; j += 1) {
      chords[j].classList.toggle("current", j === active);
    }
    var badges = document.querySelectorAll("#lyrics-display .lyric-chord");
    var scrolled = false;
    for (var k = 0; k < badges.length; k += 1) {
      var on = badges[k].dataset.index === String(active);
      if (on && !badges[k].classList.contains("current") && !scrolled) {
        var line = badges[k].closest(".lyric-line");
        if (line) line.scrollIntoView({ block: "nearest" });
        scrolled = true;
      }
      badges[k].classList.toggle("current", on);
    }
  }

  window.chordEntriesForLyrics = function () {
    return state.entries || [];
  };

  /* --- wiring ---------------------------------------------------------- */

  // Session expiry or logout in another tab: return to the guest page.
  // The server independently refuses the library/audio endpoints.
  function checkSession() {
    fetch("/api/auth/me", {cache: "no-store"}).then(function (r) {
      if (!r.ok) { return null; }
      return r.json();
    }).then(function (auth) {
      if (auth && !auth.signed_in) { window.location.replace("/"); }
    }).catch(function () { /* Offline: the server still enforces authorization. */ });
  }

  function requireSession(r) {
    if (r.status === 401) {
      window.location.replace("/");
      throw new Error("Sign in again to continue.");
    }
    return r;
  }

  function init() {
    window.addEventListener("pageshow", function (event) { if (event.persisted) { checkSession(); } });
    document.addEventListener("visibilitychange", function () { if (!document.hidden) { checkSession(); } });
    fillKeySelect();

    el("key-select").addEventListener("change", function (e) {
      if (e.target.value) { fetchChart({ target_key: e.target.value }); }
      else { fetchChart({ semitones: 0 }); }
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

    el("reset-key").addEventListener("click", function () { fetchChart({ semitones: 0 }); });
    el("drums-switch").addEventListener("click", function () { toggleMix("drums"); });
    el("vocals-switch").addEventListener("click", function () { toggleMix("vocals"); });
    el("start-over").addEventListener("click", function () {
      recorder.stop();
      state.songId = null;
      writeAddress(false);
      show("empty-panel");
      el("player").pause();
      listSongs();
    });

    window.addEventListener("popstate", applyAddress);

    wirePlayer();
    recorder = window.setupRecorder(state, formatTime);
    wireLibrary();
    listSongs();
    if (readAddress()) { applyAddress(); }       // a shared link or a reload

    el("player").addEventListener("timeupdate", highlightCurrent);
  }

  window.openSongById = function (songId) {
    if (songId) { loadSong(String(songId)); }
  };

  function updateSongMetadata(event) {
    var detail = event && event.detail;
    if (!detail || !state.songId ||
        String(detail.id).toLowerCase() !== String(state.songId).toLowerCase()) {
      return;
    }
    var name = detail.track || "";
    var artist = detail.artist || "";
    if (name) {
      el("song-title").textContent = name;
      el("player-title").textContent = name;
    }
    el("song-artist").textContent = artist;
    state.artist = artist;
    describePlayer();
    if (libraryLoaded) {
      librarySongs.forEach(function (song) {
        if (String(song.id).toLowerCase() === String(detail.id).toLowerCase()) {
          song.track = name || song.track;
          song.artist = artist || song.artist;
        }
      });
      renderLibrary();
    }
  }

  window.addEventListener("singerist-library-updated", listSongs);
  window.addEventListener("singerist-song-metadata", updateSongMetadata);
  document.addEventListener("DOMContentLoaded", init);
}());
