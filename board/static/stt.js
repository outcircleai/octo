/* Octo-OSS Shared Live STT Client (Deepgram WebSocket + MediaRecorder).
 * Single source of truth for resilient browser dictation across Octo pages:
 * - Region-matched token & WebSocket endpoint via /api/dg-token (no silent EU->US downgrade)
 * - Explicit container mimeType selection (Chrome/CrOS/Android/Firefox/Safari)
 * - Bidirectional watchdog: detects BOTH MediaRecorder/mic stalls AND upstream Deepgram freezes
 * - Smart KeepAlive (only when paused or audio is healthy — never masks dead mic)
 * - Graceful stop: flushes final MediaRecorder chunk + receives Deepgram CloseStream finals
 * - Race-safe lifecycle: double-click proof, AbortController timeouts, zero mic/timer leaks
 * - Bounded sliding-window auto-reconnect (fresh MediaRecorder = fresh EBML header)
 * - Fail-loudly reporting + privacy-safe diagnostic beacon (/api/stt-diag, zero speech text)
 */
(function (root) {
  "use strict";

  const FALLBACK_WS = "wss://api.deepgram.com/v1/listen";
  const ALLOWED_WS_RE = /^wss:\/\/api(?:\.eu)?\.deepgram\.com\/v1\/listen$/;
  const NON_RECOVERABLE_WS_CODES = new Set([1002, 1003, 1008, 4000, 4001, 4003, 4401, 4403]);

  function pickMimeType() {
    if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
      return "";
    }
    const candidates = [
      "audio/webm;codecs=opus",
      "audio/webm",
      "audio/ogg;codecs=opus",
      "audio/mp4"
    ];
    for (let i = 0; i < candidates.length; i++) {
      try {
        if (MediaRecorder.isTypeSupported(candidates[i])) return candidates[i];
      } catch (_) {}
    }
    return "";
  }

  function safeWsBase(candidate) {
    const s = String(candidate || "").trim();
    return ALLOWED_WS_RE.test(s) ? s : FALLBACK_WS;
  }

  function buildWsUrl(base, params) {
    const q = new URLSearchParams();
    const src = params || {};
    Object.keys(src).forEach((k) => {
      const v = src[k];
      if (v === undefined || v === null || v === "") return;
      if (k === "keyterm" && Array.isArray(v)) {
        v.forEach((item) => { if (item) q.append("keyterm", String(item)); });
      } else {
        q.set(k, String(v));
      }
    });
    const qs = q.toString();
    return qs ? `${base}?${qs}` : base;
  }

  function beepAlert() {
    try {
      const AC = root.AudioContext || root.webkitAudioContext;
      if (!AC) return;
      const ctx = new AC();
      const now = ctx.currentTime;
      const playTone = (freq, start, dur) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(freq, start);
        gain.gain.setValueAtTime(0.001, start);
        gain.gain.linearRampToValueAtTime(0.07, start + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.001, start + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(start);
        osc.stop(start + dur + 0.01);
      };
      playTone(580, now, 0.12);
      playTone(410, now + 0.14, 0.16);
      setTimeout(() => { try { ctx.close(); } catch (_) {} }, 500);
    } catch (_) {}
  }

  function safeCall(fn, arg1, arg2) {
    if (typeof fn !== "function") return;
    try { fn(arg1, arg2); } catch (_) {}
  }

  function createSession(opts) {
    const cfg = Object.assign({
      tokenUrl: "/api/dg-token",
      diagUrl: "/api/stt-diag",
      page: "board",
      params: {
        model: "nova-3",
        language: "multi",
        smart_format: "true",
        interim_results: "true",
        endpointing: "1600",
        mip_opt_out: "true"
      },
      stream: null,
      getStream: null,
      isPaused: () => false,
      allowRegionFallback: false,
      maxReconnects: 2,
      maxDropsInWindow: 3,
      dropWindowMs: 120000,
      timesliceMs: 250,
      fetchTimeoutMs: 8000,
      connectTimeoutMs: 10000,
      gracefulStopMs: 1200,
      stallWarnMs: 3500,
      stallFailMs: 7000,
      dgSilentFailMs: 6500,
      muteFailMs: 4500,
      reconnectDelayMs: 650,
      onState: () => {},
      onTranscript: () => {},
      onError: () => {}
    }, opts || {});

    let ws = null;
    let rec = null;
    let stream = cfg.stream || null;
    const ownsStream = !cfg.stream && typeof cfg.getStream !== "function";
    let started = false;
    let userStopped = false;
    let active = false;
    let openedOnce = false; // session-wide: never reset on reconnect
    let attemptId = 0;
    let consecutiveDrops = 0;
    let dropTimestamps = [];
    let forceGlobalWs = false;
    let activeHost = "global";
    let activeMime = "";
    let sessionStartedAt = 0;
    let lastAudioAt = 0;
    let lastSentAt = 0;
    let lastDgMsgAt = 0;
    let audioChunksSinceOpen = 0;
    let dgMsgsSinceOpen = 0;
    let inWarn = false;
    let lastDgErr = "";
    let wdTimer = null;
    let connectTimer = null;
    let retryTimer = null;
    let muteTimer = null;
    let fetchAbort = null;
    let drainingWs = null;
    let drainTimer = null;
    let boundTrack = null;

    function clearTimers() {
      if (wdTimer) { clearInterval(wdTimer); wdTimer = null; }
      if (connectTimer) { clearTimeout(connectTimer); connectTimer = null; }
      if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
      if (muteTimer) { clearTimeout(muteTimer); muteTimer = null; }
      if (fetchAbort) { try { fetchAbort.abort(); } catch (_) {} fetchAbort = null; }
    }

    function clearDrain(forceClose) {
      if (drainTimer) { clearTimeout(drainTimer); drainTimer = null; }
      if (drainingWs) {
        const w = drainingWs;
        drainingWs = null;
        try { w.onopen = null; w.onmessage = null; w.onerror = null; w.onclose = null; } catch (_) {}
        if (forceClose) {
          try { if (w.readyState === 0 || w.readyState === 1) w.close(1000, "client_stop"); } catch (_) {}
        }
      }
    }

    function unbindTrack() {
      if (!boundTrack) return;
      try { boundTrack.onended = null; boundTrack.onmute = null; boundTrack.onunmute = null; } catch (_) {}
      boundTrack = null;
    }

    function stopTracksOn(s) {
      if (!s || typeof s.getTracks !== "function") return;
      try { s.getTracks().forEach((t) => { try { t.stop(); } catch (_) {} }); } catch (_) {}
    }

    function releaseStream() {
      unbindTrack();
      if (ownsStream && stream) {
        stopTracksOn(stream);
        stream = null;
      }
    }

    function reportDiag(code, reason, recoverable) {
      if (!cfg.diagUrl || typeof root.fetch !== "function") return;
      try {
        const durS = sessionStartedAt ? Math.round((Date.now() - sessionStartedAt) / 100) / 10 : 0;
        const payload = {
          code: String(code || "unknown").slice(0, 40),
          reason: String(reason || "").slice(0, 180),
          host: activeHost,
          mime: activeMime.slice(0, 48),
          dur_s: durS,
          chunks: audioChunksSinceOpen,
          msgs: dgMsgsSinceOpen,
          attempt: consecutiveDrops,
          recoverable: Boolean(recoverable),
          page: String(cfg.page || "board").slice(0, 24)
        };
        const p = root.fetch(cfg.diagUrl, {
          method: "POST",
          credentials: "same-origin",
          keepalive: true,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        if (p && typeof p.catch === "function") p.catch(() => {});
      } catch (_) {}
    }

    function teardownAttemptHard() {
      clearTimers();
      clearDrain(true);
      const oldRec = rec;
      rec = null;
      if (oldRec) {
        try { oldRec.ondataavailable = null; oldRec.onerror = null; oldRec.onstop = null; } catch (_) {}
        try { if (oldRec.state !== "inactive") oldRec.stop(); } catch (_) {}
      }
      const oldWs = ws;
      ws = null;
      if (oldWs) {
        try { oldWs.onopen = null; oldWs.onmessage = null; oldWs.onerror = null; oldWs.onclose = null; } catch (_) {}
        try { if (oldWs.readyState === 0 || oldWs.readyState === 1) oldWs.close(); } catch (_) {}
      }
    }

    function failHard(code, reason) {
      active = false;
      started = false;
      userStopped = true;
      attemptId += 1;
      teardownAttemptHard();
      releaseStream();
      reportDiag(code, reason, false);
      const info = { code: String(code || "unknown"), reason: String(reason || code || "unknown"), recoverable: false };
      safeCall(cfg.onError, info);
      safeCall(cfg.onState, "error", info);
    }

    function handleDrop(code, reason, optsDrop) {
      if (userStopped) return;
      const dOpts = optsDrop || {};
      const numCode = Number(code);
      const nonRec = Boolean(dOpts.fatal) || NON_RECOVERABLE_WS_CODES.has(numCode);
      teardownAttemptHard();
      if (dOpts.reacquireStream) {
        if (ownsStream) {
          releaseStream();
        } else if (typeof cfg.getStream === "function") {
          unbindTrack();
          stream = null;
        }
      }

      // Optional explicit EU -> Global fallback ONLY before first open in this session (never silent mid-session)
      if (cfg.allowRegionFallback && !openedOnce && !forceGlobalWs && dOpts.wasEu && !dOpts.fatal) {
        forceGlobalWs = true;
        reportDiag(code, "region_downgrade: " + reason, true);
        safeCall(cfg.onState, "warn", {
          code: "region_downgrade",
          reason: "EU endpoint unreachable — switching to global endpoint"
        });
        retryTimer = setTimeout(() => { if (!userStopped) connect(); }, 250);
        return;
      }

      const now = Date.now();
      dropTimestamps = dropTimestamps.filter((ts) => (now - ts) < cfg.dropWindowMs);
      dropTimestamps.push(now);
      consecutiveDrops += 1;

      const withinWindow = dropTimestamps.length <= cfg.maxDropsInWindow;
      const withinConsecutive = consecutiveDrops <= cfg.maxReconnects;

      if (!nonRec && withinWindow && withinConsecutive) {
        reportDiag(code, reason, true);
        const detail = {
          attempt: consecutiveDrops,
          max: cfg.maxReconnects,
          windowCount: dropTimestamps.length,
          windowMax: cfg.maxDropsInWindow,
          code: String(code || ""),
          reason: String(reason || "")
        };
        safeCall(cfg.onError, { code: detail.code, reason: detail.reason, recoverable: true, attempt: consecutiveDrops });
        safeCall(cfg.onState, "reconnecting", detail);
        retryTimer = setTimeout(() => { if (!userStopped) connect(); }, cfg.reconnectDelayMs);
        return;
      }
      const finalReason = !withinWindow && !nonRec
        ? `${reason} (${dropTimestamps.length} drops in ${Math.round(cfg.dropWindowMs / 1000)}s)`
        : reason;
      failHard(code, finalReason);
    }

    function bindTrack(s, myAttempt) {
      unbindTrack();
      const tracks = s && typeof s.getAudioTracks === "function" ? s.getAudioTracks() : [];
      const tr = tracks[0];
      if (!tr) return;
      boundTrack = tr;
      tr.onended = () => {
        if (userStopped || myAttempt !== attemptId) return;
        const canReacquire = ownsStream || typeof cfg.getStream === "function";
        handleDrop("mic_ended", "Microphone stream ended", {
          reacquireStream: canReacquire,
          fatal: !canReacquire
        });
      };
      tr.onmute = () => {
        if (userStopped || myAttempt !== attemptId) return;
        inWarn = true;
        safeCall(cfg.onState, "warn", { code: "mic_muted", reason: "Microphone muted or interrupted" });
        if (muteTimer) clearTimeout(muteTimer);
        muteTimer = setTimeout(() => {
          if (userStopped || myAttempt !== attemptId) return;
          if (boundTrack && boundTrack.muted) {
            const canReacquire = ownsStream || typeof cfg.getStream === "function";
            handleDrop("mic_muted", "Microphone stayed muted", {
              reacquireStream: canReacquire,
              fatal: !canReacquire
            });
          }
        }, cfg.muteFailMs);
      };
      tr.onunmute = () => {
        if (muteTimer) { clearTimeout(muteTimer); muteTimer = null; }
        if (!userStopped && myAttempt === attemptId && ws && ws.readyState === 1) {
          inWarn = false;
          safeCall(cfg.onState, "listening", { reconnected: consecutiveDrops > 0, host: activeHost, mimeType: activeMime });
        }
      };
    }

    async function ensureStream(myAttempt) {
      if (stream) {
        const live = typeof stream.getAudioTracks === "function" &&
          stream.getAudioTracks().some((t) => t.readyState === "live");
        if (live) return stream;
        if (ownsStream) {
          releaseStream();
        } else if (typeof cfg.getStream === "function") {
          unbindTrack();
          stream = null;
        } else {
          const err = new Error("Audio stream is no longer live");
          err.fatal = true;
          throw err;
        }
      }
      let acquired;
      if (typeof cfg.getStream === "function") {
        acquired = await cfg.getStream();
      } else {
        acquired = await root.navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
        });
      }
      // Guard against stop() / supersede while getUserMedia / getStream was pending (prevents live mic leak)
      if (userStopped || myAttempt !== attemptId) {
        stopTracksOn(acquired);
        return null;
      }
      if (!acquired) return null;
      stream = acquired;
      return stream;
    }

    async function fetchToken() {
      const fetchOpts = { method: "POST", credentials: "same-origin" };
      let tId = null;
      if (typeof root.AbortController === "function") {
        fetchAbort = new root.AbortController();
        fetchOpts.signal = fetchAbort.signal;
        tId = setTimeout(() => {
          try { if (fetchAbort) fetchAbort.abort(); } catch (_) {}
        }, cfg.fetchTimeoutMs);
      }
      try {
        const r = await root.fetch(cfg.tokenUrl, fetchOpts);
        const j = await r.json().catch(() => ({}));
        if (!r.ok || !j.token) {
          const err = new Error(j.error || ("HTTP " + r.status));
          err.httpStatus = r.status;
          throw err;
        }
        return j;
      } catch (err) {
        if (err && err.name === "AbortError") {
          const te = new Error("Token request timed out");
          te.code = "token_timeout";
          throw te;
        }
        throw err;
      } finally {
        if (tId) clearTimeout(tId);
        fetchAbort = null;
      }
    }

    async function connect() {
      if (userStopped) return;
      const myAttempt = ++attemptId;
      lastDgErr = "";
      inWarn = false;
      audioChunksSinceOpen = 0;
      dgMsgsSinceOpen = 0;
      if (consecutiveDrops === 0) {
        safeCall(cfg.onState, "connecting", {});
      }

      let tk;
      try {
        const [tokRes, s] = await Promise.all([fetchToken(), ensureStream(myAttempt)]);
        if (userStopped || myAttempt !== attemptId || !s) {
          if (userStopped) releaseStream();
          return;
        }
        tk = tokRes;
      } catch (err) {
        if (userStopped || myAttempt !== attemptId) {
          releaseStream();
          return;
        }
        const st = err && err.httpStatus;
        const name = err && err.name;
        const code = st || (err && err.code) || name || "init_error";
        const fatal = Boolean(err && err.fatal) || st === 401 || st === 403 || st === 503 ||
          name === "NotAllowedError" || name === "NotFoundError";
        handleDrop(code, (err && err.message) || String(err), { fatal });
        return;
      }

      if (userStopped || myAttempt !== attemptId) {
        releaseStream();
        return;
      }

      const baseWs = forceGlobalWs ? FALLBACK_WS : safeWsBase(tk.ws_url);
      const wasEu = baseWs.indexOf("api.eu.deepgram.com") !== -1;
      activeHost = wasEu ? "eu" : "global";
      const url = buildWsUrl(baseWs, cfg.params);
      let sock;
      try {
        sock = new root.WebSocket(url, ["bearer", tk.token]);
      } catch (err) {
        handleDrop("ws_ctor", (err && err.message) || String(err), { fatal: true });
        return;
      }
      ws = sock;

      connectTimer = setTimeout(() => {
        if (userStopped || myAttempt !== attemptId || sock !== ws) return;
        if (sock.readyState === 0) {
          handleDrop("ws_timeout", "WebSocket handshake timed out", { wasEu });
        }
      }, cfg.connectTimeoutMs);

      sock.onopen = () => {
        if (connectTimer) { clearTimeout(connectTimer); connectTimer = null; }
        if (userStopped || myAttempt !== attemptId || sock !== ws) {
          try { sock.close(1000, "stale"); } catch (_) {}
          return;
        }
        openedOnce = true;
        active = true;
        const now = Date.now();
        lastAudioAt = now;
        lastSentAt = now;
        lastDgMsgAt = now;
        bindTrack(stream, myAttempt);

        const mimeType = pickMimeType();
        activeMime = mimeType;
        try {
          rec = mimeType ? new root.MediaRecorder(stream, { mimeType }) : new root.MediaRecorder(stream);
        } catch (_) {
          rec = new root.MediaRecorder(stream);
        }
        const myRec = rec;
        myRec.ondataavailable = (e) => {
          if (myAttempt !== attemptId || sock !== ws) return;
          if (e && e.data && e.data.size > 0) {
            const t = Date.now();
            lastAudioAt = t;
            if (!cfg.isPaused() && sock.readyState === 1) {
              try {
                sock.send(e.data);
                lastSentAt = t;
                audioChunksSinceOpen += 1;
              } catch (_) {}
            }
            if (!userStopped && inWarn && (!boundTrack || !boundTrack.muted)) {
              inWarn = false;
              safeCall(cfg.onState, "listening", { recoveredFromWarn: true, host: activeHost, mimeType: activeMime });
            }
          }
        };
        myRec.onerror = (ev) => {
          if (userStopped || myAttempt !== attemptId) return;
          const msg = (ev && ev.error && (ev.error.message || ev.error.name)) || "MediaRecorder error";
          handleDrop("recorder_error", msg);
        };
        myRec.onstop = () => {
          if (userStopped || myAttempt !== attemptId || myRec !== rec) return;
          handleDrop("recorder_stopped", "MediaRecorder stopped unexpectedly");
        };
        try {
          myRec.start(cfg.timesliceMs);
        } catch (err) {
          handleDrop("recorder_start", (err && err.message) || String(err));
          return;
        }

        // Bidirectional Watchdog (2 s): detects BOTH local MediaRecorder/mic stalls AND upstream Deepgram freezes
        wdTimer = setInterval(() => {
          if (userStopped || myAttempt !== attemptId || sock !== ws || sock.readyState !== 1) return;
          const t = Date.now();
          const paused = Boolean(cfg.isPaused());
          if (paused) {
            lastAudioAt = t;
            lastDgMsgAt = t;
            if (t - lastSentAt >= 4500) {
              try { sock.send(JSON.stringify({ type: "KeepAlive" })); lastSentAt = t; } catch (_) {}
            }
            return;
          }
          if (boundTrack && boundTrack.readyState !== "live") {
            const canReacquire = ownsStream || typeof cfg.getStream === "function";
            handleDrop("mic_ended", "Microphone track no longer live", {
              reacquireStream: canReacquire,
              fatal: !canReacquire
            });
            return;
          }
          const sinceAudio = t - lastAudioAt;
          if (sinceAudio >= cfg.stallFailMs) {
            const canReacquire = ownsStream || typeof cfg.getStream === "function";
            handleDrop("audio_stall", `No microphone audio for ${Math.round(sinceAudio / 1000)}s`, {
              reacquireStream: canReacquire
            });
            return;
          }
          if (sinceAudio >= cfg.stallWarnMs) {
            try { if (rec && rec.state === "recording" && typeof rec.requestData === "function") rec.requestData(); } catch (_) {}
            if (!inWarn) {
              inWarn = true;
              safeCall(cfg.onState, "warn", { code: "audio_stall_check", reason: "Checking microphone signal…" });
            }
            return;
          }
          // Upstream freeze check: Deepgram Nova-3 emits ~1s Results heartbeats even during pure silence
          const sinceDg = t - lastDgMsgAt;
          if (audioChunksSinceOpen > 0 && sinceDg >= cfg.dgSilentFailMs) {
            handleDrop("dg_silent", `No response from Deepgram for ${Math.round(sinceDg / 1000)}s`, { wasEu });
            return;
          }
          // Smart KeepAlive only when audio pipeline is healthy (never masks a stalled recorder)
          if (t - lastSentAt >= 4500 && sinceAudio < cfg.stallWarnMs) {
            try { sock.send(JSON.stringify({ type: "KeepAlive" })); lastSentAt = t; } catch (_) {}
          }
        }, 2000);

        safeCall(cfg.onState, "listening", {
          reconnected: consecutiveDrops > 0,
          host: activeHost,
          mimeType: activeMime
        });
      };

      sock.onmessage = (e) => {
        if (myAttempt !== attemptId || sock !== ws) return;
        lastDgMsgAt = Date.now();
        dgMsgsSinceOpen += 1;
        if (consecutiveDrops > 0 && dgMsgsSinceOpen >= 3) {
          consecutiveDrops = 0; // consecutive streak cleared; sliding window dropTimestamps still caps chronic loops
        }
        let d;
        try { d = JSON.parse(e.data); } catch (_) { return; }
        if (d.type === "Error" || d.err_code || d.err_msg) {
          lastDgErr = String(d.description || d.err_msg || d.message || d.err_code || "Deepgram error");
          return;
        }
        if (d.type !== "Results") return;
        const alt = d.channel && d.channel.alternatives && d.channel.alternatives[0];
        if (!alt || alt.transcript == null) return;
        if (userStopped && !d.is_final) return;
        safeCall(cfg.onTranscript, {
          text: String(alt.transcript),
          isFinal: Boolean(d.is_final),
          speechFinal: Boolean(d.speech_final),
          raw: d
        });
      };

      sock.onerror = () => {
        if (userStopped || myAttempt !== attemptId || sock !== ws) return;
        if (!lastDgErr) lastDgErr = "WebSocket transport error";
      };

      sock.onclose = (ev) => {
        if (connectTimer) { clearTimeout(connectTimer); connectTimer = null; }
        if (userStopped || myAttempt !== attemptId || sock !== ws) return;
        const code = ev && ev.code ? ev.code : 1006;
        let reason = (ev && ev.reason) || lastDgErr || "";
        if (!reason) {
          if (code === 1011) reason = "Deepgram timeout (1011)";
          else if (code === 1006 && !openedOnce) reason = "Handshake failed (1006 — check Deepgram auth/region)";
          else reason = `Stream closed (${code})`;
        }
        handleDrop(code, reason, { wasEu });
      };
    }

    function stop() {
      if (userStopped && !started) return;
      userStopped = true;
      started = false;
      active = false;
      clearTimers();
      unbindTrack();

      const oldRec = rec;
      const oldWs = ws;
      rec = null;
      ws = null;

      const finishDrain = () => {
        if (oldWs && oldWs.readyState === 1) {
          drainingWs = oldWs;
          // Keep receiving final flushed transcripts until Deepgram closes (~30ms) or timeout
          oldWs.onmessage = (e) => {
            let d;
            try { d = JSON.parse(e.data); } catch (_) { return; }
            if (d.type !== "Results" || !d.is_final) return;
            const alt = d.channel && d.channel.alternatives && d.channel.alternatives[0];
            if (!alt || !alt.transcript) return;
            safeCall(cfg.onTranscript, {
              text: String(alt.transcript),
              isFinal: true,
              speechFinal: Boolean(d.speech_final),
              raw: d
            });
          };
          oldWs.onerror = null;
          oldWs.onclose = () => { clearDrain(false); };
          try { oldWs.send(JSON.stringify({ type: "CloseStream" })); } catch (_) {}
          drainTimer = setTimeout(() => { clearDrain(true); }, cfg.gracefulStopMs);
        } else if (oldWs) {
          try { oldWs.onopen = null; oldWs.onmessage = null; oldWs.onerror = null; oldWs.onclose = null; } catch (_) {}
          try { if (oldWs.readyState === 0) oldWs.close(); } catch (_) {}
        }
        releaseStream();
        safeCall(cfg.onState, "stopped", { manual: true });
      };

      if (oldRec && oldRec.state !== "inactive") {
        let done = false;
        const once = () => {
          if (done) return;
          done = true;
          try { oldRec.ondataavailable = null; oldRec.onerror = null; oldRec.onstop = null; } catch (_) {}
          finishDrain();
        };
        // Keep ondataavailable alive so the final chunk emitted by rec.stop() reaches Deepgram before CloseStream
        oldRec.ondataavailable = (e) => {
          if (e && e.data && e.data.size > 0 && oldWs && oldWs.readyState === 1) {
            try { oldWs.send(e.data); } catch (_) {}
          }
        };
        oldRec.onerror = once;
        oldRec.onstop = once;
        try {
          oldRec.stop();
        } catch (_) {
          once();
        }
        setTimeout(once, 300);
      } else {
        if (oldRec) {
          try { oldRec.ondataavailable = null; oldRec.onerror = null; oldRec.onstop = null; } catch (_) {}
        }
        finishDrain();
      }
    }

    function destroy() {
      userStopped = true;
      started = false;
      active = false;
      attemptId += 1;
      teardownAttemptHard();
      releaseStream();
    }

    return {
      start() {
        if (started && !userStopped) return;
        clearDrain(true);
        userStopped = false;
        started = true;
        openedOnce = false;
        consecutiveDrops = 0;
        dropTimestamps = [];
        forceGlobalWs = false;
        sessionStartedAt = Date.now();
        connect();
      },
      stop,
      destroy,
      isActive() { return started && !userStopped; }
    };
  }

  root.OctoSTT = {
    createSession,
    pickMimeType,
    safeWsBase,
    buildWsUrl,
    beepAlert
  };
})(typeof window !== "undefined" ? window : globalThis);
