(() => {
  "use strict";
  const status = document.getElementById("lyrics-auto-status");
  if (!status) return;
  const retry = document.getElementById("alignment-retry");
  const loader = window.lyricsLoader;
  let currentSong = null, generation = 0, sequence = 0, timer = null, lastState = null;
  const announce = message => {
    status.textContent = message;
    status.hidden = !message;
  };
  const hideProgress = () => {
    if (loader) loader.hide();
  };
  const progressStage = data => {
    if (data.status === "queued") return "queued";
    if (data.stage === "preparing") return "preparing";
    if (data.stage === "syncing") return "syncing";
    return "analyzing";
  };
  const setRetry = visible => {
    if (!retry) return;
    retry.hidden = !visible;
    retry.disabled = false;
  };
  async function api(path, init) {
    const res = await fetch(path, init);
    if (res.status === 401) { location.replace("/"); throw new Error("Sign in again."); }
    const body = await res.json();
    if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : "Alignment request failed.");
    return body;
  }
  const endpoint = id => "/api/private/songs/" + encodeURIComponent(id) + "/alignment";
  const current = (mine, token) => mine === generation && token === sequence;
  async function refreshSheet(id) {
    if (!window.refreshAlignedSheet) return;
    try { await window.refreshAlignedSheet(id); } catch (_) { /* keep lyrics editable */ }
  }
  function stopTimer() {
    if (timer) { clearTimeout(timer); timer = null; }
  }
  async function update(data, mine, token, id) {
    if (!current(mine, token)) return;
    const stateKey = id + ":" + (data.available ? "1" : "0") + ":" +
      (data.reason || "") + ":" + data.status;
    const changed = stateKey !== lastState;
    lastState = stateKey;
    if (!data.available) {
      hideProgress();
      stopTimer();
      setRetry(false);
      let message = "Lyrics and chord reference are shown separately. Automatic chord alignment is unavailable for this song.";
      if (data.reason === "expired") {
        message = "Lyrics and chord reference are shown separately. This song's audio has expired, so automatic chord alignment is unavailable.";
      } else if (data.reason === "processing") {
        message = "Lyrics are saved. Automatic chord alignment starts when this song finishes processing.";
      } else if (data.reason === "engine") {
        message = "Lyrics and chord reference are shown separately. The local alignment engine is not ready.";
      } else if (data.reason === "disabled") {
        message = "Lyrics are saved. Automatic chord alignment is not enabled for this account.";
      }
      announce(message);
      if (changed) await refreshSheet(id);
      return;
    }
    const active = data.status === "queued" || data.status === "running";
    if (active) {
      setRetry(false);
      if (loader) {
        loader.show(progressStage(data));
        announce("");
      } else {
        announce(data.status === "queued"
          ? (data.message || "There's a high volume of requests at the moment. Please wait — your chord sync is in the queue and will start automatically.")
          : "Matching lyric words to the chord reference… This may take several minutes.");
      }
      if (changed) await refreshSheet(id);
      if (!current(mine, token)) return;
      stopTimer();
      timer = setTimeout(async () => {
        if (!current(mine, token)) return;
        const nextToken = ++sequence;
        try {
          const next = await api(endpoint(id));
          await update(next, mine, nextToken, id);
        } catch (e) {
          if (current(mine, nextToken)) {
            hideProgress();
            announce(e.message);
          }
        }
      }, 2500);
    } else if (data.status === "done") {
      stopTimer();
      setRetry(false);
      const hadLoader = Boolean(loader && loader.visible());
      if (hadLoader) loader.show("finishing");
      if (changed) await refreshSheet(id);
      if (!current(mine, token)) return;
      hideProgress();
      announce("");
    } else if (data.status === "failed") {
      stopTimer();
      hideProgress();
      setRetry(currentSong && currentSong.id === id);
      announce((data.error || "Could not reliably align these lyrics.") +
        " Lyrics and chord reference stay separate; edit the lyrics or retry alignment.");
      if (changed) await refreshSheet(id);
    } else {
      stopTimer();
      hideProgress();
      setRetry(false);
      announce("");
      if (changed) await refreshSheet(id);
    }
  }
  window.openAlignment = song => {
    stopTimer();
    hideProgress();
    const mine = ++generation;
    currentSong = song;
    lastState = null;
    setRetry(false);
    announce("");
    if (!song.private_media || song.has_sheet) return;
    const id = song.id;
    const token = ++sequence;
    api(endpoint(id)).then(data => update(data, mine, token, id))
      .catch(e => { if (current(mine, token)) { hideProgress(); announce(e.message); } });
  };
  window.suspendAlignment = () => {
    stopTimer();
    sequence += 1;
  };
  window.alignLyricsAutomatically = async (song, text, allowRetry = false) => {
    if (!currentSong || currentSong.id !== song.id) return;
    if (!song.private_media || song.has_sheet || !text || !text.trim()) {
      hideProgress();
      return;
    }
    const mine = generation, id = song.id;
    const token = ++sequence;
    stopTimer();
    if (loader && loader.visible()) loader.show("starting");
    try {
      const existing = await api(endpoint(id));
      if (!current(mine, token)) return;
      if (!existing.available) {
        await update(existing, mine, token, id);
        return;
      }
      if (["queued", "running", "done"].includes(existing.status) ||
          (existing.status === "failed" && !allowRetry)) {
        // Opening saved lyrics must never burn retries on a known failure;
        // the explicit retry control or a fresh save starts a new attempt.
        await update(existing, mine, token, id);
        return;
      }
      setRetry(false);
      if (loader) { loader.show("starting"); announce(""); }
      else announce("Starting automatic chord alignment…");
      const data = await api(endpoint(id), {
        method: "POST", headers: { "Content-Type": "application/json" },
        // Retrieving or pasting lyrics authorizes aligning this recording.
        body: JSON.stringify({text,language:"auto",rights:true})
      });
      if (!current(mine, token)) return;
      await update(data, mine, token, id);
    } catch (e) {
      if (current(mine, token)) {
        hideProgress();
        announce(e.message + " Lyrics are still available to edit.");
      }
    }
  };
  window.clearLyricsAlignment = async song => {
    if (!song.private_media || song.has_sheet) return;
    hideProgress();
    const mine = generation, id = song.id;
    const token = ++sequence;
    stopTimer();
    setRetry(false);
    try {
      const data = await api(endpoint(id) + "/remove", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}"
      });
      if (!current(mine, token)) return;
      if (data.status === "none") announce("");
      lastState = null;
      if (window.refreshAlignedSheet) await refreshSheet(id);
    } catch (e) {
      if (current(mine, token)) announce(e.message);
    }
  };
  if (retry) {
    retry.addEventListener("click", async () => {
      const song = currentSong;
      if (!song) return;
      const input = document.getElementById("lyrics-input");
      const text = song.lyrics || (input && input.value) || "";
      if (!text.trim()) return;
      retry.disabled = true;
      try {
        await window.alignLyricsAutomatically(song, text, true);
      } finally {
        if (retry && retry.hidden === false) retry.disabled = false;
      }
    });
  }
})();
