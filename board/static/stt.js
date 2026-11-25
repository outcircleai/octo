/* Octo-OSS Shared Live STT Client (Deepgram WebSocket + MediaRecorder).
 * Single source of truth for resilient browser dictation across Octo pages:
 * - Region-aware endpoint via /api/dg-token (with automatic EU -> global fallback on handshake failure)
 * - Explicit container mimeType selection (Chrome/CrOS/Android/Firefox/Safari)
 * - Audio-chunk watchdog + smart KeepAlive (never masks a dead mic or stalled MediaRecorder)
 * - Track/Recorder error & mute listeners + zero timer leaks
 * - Container-safe auto-reconnect (fresh MediaRecorder = fresh EBML header)
 * - Fail-loudly error reporting with exact close code/reason + optional subtle WebAudio alert beep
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

  function createSession(opts) {
    const cfg = Object.assign({
      tokenUrl: "/api/dg-token",
      params: {
        model: "nova-3",
        language: "multi",
        smart_format: "true",
        interim_results: "true",
        endpointing: "1600",
        mip_opt_out: "true"
      },
      stream: null,
      isPaused: () => false,
      maxReconnects: 2,
      timesliceMs: 250,
      stallWarnMs: 4000,
      stallFailMs: 7000,
      muteFailMs: 4500,
      reconnectDelayMs: 650,
      healthyResetMs: 15000,
      onState: () => {},
      onTranscript: () => {},
      onError: () => {}
    }, opts || {});

    let ws = null;
    let rec = null;
    let stream = cfg.stream || null;
    const ownsStream = !cfg.stream;
    let userStopped = false;
    let active = false;
    let openedOnce = false;
    let attemptId = 0;
    let reconnects = 0;
    let forceGlobalWs = false;
    let lastAudioAt = 0;
    let lastSentAt = 0;
    let lastDgErr = "";
    let healthySince = 0;
    let wdTimer = null;
    let retryTimer = null;
    let muteTimer = null;
    let closeTimers = [];
    let boundTrack = null;

    function clearTimers() {
      if (wdTimer) { clearInterval(wdTimer); wdTimer = null; }
      if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
      if (muteTimer) { clearTimeout(muteTimer); muteTimer = null; }
    }

    function unbindTrack() {
      if (!boundTrack) return;
      try { boundTrack.onended = null; boundTrack.onmute = null; boundTrack.onunmute = null; } catch (_) {}
      boundTrack = null;
    }

    function teardownAttempt(gracefulClose) {
      clearTimers();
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
        if (gracefulClose && oldWs.readyState === 1) {
          try { oldWs.send(JSON.stringify({ type: "CloseStream" })); } catch (_) {}
          const t = setTimeout(() => {
            try { oldWs.close(1000, "client_stop"); } catch (_) {}
          }, 600);
          closeTimers.push(t);
        } else {
          try { oldWs.close(); } catch (_) {}
        }
      }
    }

    function releaseStream() {
      unbindTrack();
      if (ownsStream && stream) {
        try { stream.getTracks().forEach((t) => t.stop()); } catch (_) {}
        stream = null;
      }
    }

    function failHard(code, reason) {
      active = false;
      userStopped = true;
      teardownAttempt(false);
      releaseStream();
      const info = { code: String(code || "unknown"), reason: String(reason || code || "unknown"), recoverable: false };
      try { cfg.onError(info); } catch (_) {}
      try { cfg.onState("error", info); } catch (_) {}
    }

    function handleDrop(code, reason, optsDrop) {
      if (userStopped) return;
      const dOpts = optsDrop || {};
      const numCode = Number(code);
      const nonRec = Boolean(dOpts.fatal) || NON_RECOVERABLE_WS_CODES.has(numCode);
      teardownAttempt(false);
      if (dOpts.reacquireStream && ownsStream) {
        releaseStream();
      }
      // If EU endpoint failed before ever opening, do one free fallback to global endpoint
      if (!openedOnce && !forceGlobalWs && dOpts.wasEu) {
        forceGlobalWs = true;
        cfg.onState("reconnecting", { attempt: 1, max: cfg.maxReconnects, code, reason: "EU→Global fallback" });
        retryTimer = setTimeout(() => { if (!userStopped) connect(); }, 200);
        return;
      }
      if (!nonRec && reconnects < cfg.maxReconnects) {
        reconnects += 1;
        const detail = { attempt: reconnects, max: cfg.maxReconnects, code: String(code || ""), reason: String(reason || "") };
        try { cfg.onError({ code: detail.code, reason: detail.reason, recoverable: true, attempt: reconnects }); } catch (_) {}
        try { cfg.onState("reconnecting", detail); } catch (_) {}
        retryTimer = setTimeout(() => { if (!userStopped) connect(); }, cfg.reconnectDelayMs);
        return;
      }
      failHard(code, reason);
    }

    function bindTrack(s, myAttempt) {
      unbindTrack();
      const tracks = s && typeof s.getAudioTracks === "function" ? s.getAudioTracks() : [];
      const tr = tracks[0];
      if (!tr) return;
      boundTrack = tr;
      tr.onended = () => {
        if (userStopped || myAttempt !== attemptId) return;
        handleDrop("mic_ended", "Microphone stream ended", { reacquireStream: ownsStream });
      };
      tr.onmute = () => {
        if (userStopped || myAttempt !== attemptId) return;
        cfg.onState("warn", { code: "mic_muted", reason: "Microphone muted or interrupted" });
        if (muteTimer) clearTimeout(muteTimer);
        muteTimer = setTimeout(() => {
          if (userStopped || myAttempt !== attemptId) return;
          if (boundTrack && boundTrack.muted) {
            handleDrop("mic_muted", "Microphone stayed muted", { reacquireStream: ownsStream });
          }
        }, cfg.muteFailMs);
      };
      tr.onunmute = () => {
        if (muteTimer) { clearTimeout(muteTimer); muteTimer = null; }
        if (!userStopped && myAttempt === attemptId && ws && ws.readyState === 1) {
          cfg.onState("listening", { reconnected: reconnects > 0 });
        }
      };
    }

    async function ensureStream() {
      if (stream) {
        const live = typeof stream.getAudioTracks === "function" &&
          stream.getAudioTracks().some((t) => t.readyState === "live");
        if (live) return stream;
        if (!ownsStream) throw new Error("Audio stream is no longer live");
        releaseStream();
      }
      stream = await root.navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
      });
      return stream;
    }

    async function connect() {
      if (userStopped) return;
      const myAttempt = ++attemptId;
      lastDgErr = "";
      openedOnce = false;
      if (reconnects === 0) {
        cfg.onState("connecting", {});
      }
      let tk;
      try {
        const tokenReq = root.fetch(cfg.tokenUrl, { method: "POST", credentials: "same-origin" })
          .then(async (r) => {
            const j = await r.json().catch(() => ({}));
            if (!r.ok || !j.token) {
              const err = new Error(j.error || ("HTTP " + r.status));
              err.httpStatus = r.status;
              throw err;
            }
            return j;
          });
        const [tokRes] = await Promise.all([tokenReq, ensureStream()]);
        tk = tokRes;
      } catch (err) {
        if (userStopped || myAttempt !== attemptId) return;
        const st = err && err.httpStatus;
        const name = err && err.name;
        const fatal = st === 401 || st === 403 || st === 503 || name === "NotAllowedError" || name === "NotFoundError";
        handleDrop(st || name || "init_error", (err && err.message) || String(err), { fatal });
        return;
      }

      if (userStopped || myAttempt !== attemptId) return;

      const baseWs = forceGlobalWs ? FALLBACK_WS : safeWsBase(tk.ws_url);
      const wasEu = baseWs.indexOf("api.eu.deepgram.com") !== -1;
      const url = buildWsUrl(baseWs, cfg.params);
      let sock;
      try {
        sock = new root.WebSocket(url, ["bearer", tk.token]);
      } catch (err) {
        handleDrop("ws_ctor", (err && err.message) || String(err), { fatal: true });
        return;
      }
      ws = sock;

      sock.onopen = () => {
        if (userStopped || myAttempt !== attemptId || sock !== ws) {
          try { sock.close(); } catch (_) {}
          return;
        }
        openedOnce = true;
        active = true;
        healthySince = Date.now();
        lastAudioAt = Date.now();
        lastSentAt = Date.now();
        bindTrack(stream, myAttempt);

        const mimeType = pickMimeType();
        try {
          rec = mimeType ? new root.MediaRecorder(stream, { mimeType }) : new root.MediaRecorder(stream);
        } catch (_) {
          rec = new root.MediaRecorder(stream);
        }
        const myRec = rec;
        myRec.ondataavailable = (e) => {
          if (userStopped || myAttempt !== attemptId || sock !== ws) return;
          if (e && e.data && e.data.size > 0) {
            const now = Date.now();
            lastAudioAt = now;
            if (!cfg.isPaused() && sock.readyState === 1) {
              try {
                sock.send(e.data);
                lastSentAt = now;
              } catch (_) {}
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

        // Watchdog (2 s): detects MediaRecorder/mic stalls and sends smart KeepAlive only when safe
        wdTimer = setInterval(() => {
          if (userStopped || myAttempt !== attemptId || sock !== ws || sock.readyState !== 1) return;
          const now = Date.now();
          if (reconnects > 0 && healthySince && (now - healthySince) >= cfg.healthyResetMs) {
            reconnects = 0;
          }
          const paused = Boolean(cfg.isPaused());
          if (paused) {
            if (now - lastSentAt >= 4500) {
              try { sock.send(JSON.stringify({ type: "KeepAlive" })); lastSentAt = now; } catch (_) {}
            }
            return;
          }
          if (boundTrack && boundTrack.readyState !== "live") {
            handleDrop("mic_ended", "Microphone track no longer live", { reacquireStream: ownsStream });
            return;
          }
          const sinceAudio = now - lastAudioAt;
          if (sinceAudio >= cfg.stallFailMs) {
            handleDrop("audio_stall", `No microphone audio for ${Math.round(sinceAudio / 1000)}s`, { reacquireStream: ownsStream });
            return;
          }
          if (sinceAudio >= cfg.stallWarnMs) {
            try { if (rec && rec.state === "recording" && typeof rec.requestData === "function") rec.requestData(); } catch (_) {}
            cfg.onState("warn", { code: "audio_stall_check", reason: "Checking microphone signal…" });
            return;
          }
          // Smart KeepAlive only when audio pipeline is healthy (never masks a stalled recorder)
          if (now - lastSentAt >= 4500 && sinceAudio < cfg.stallWarnMs) {
            try { sock.send(JSON.stringify({ type: "KeepAlive" })); lastSentAt = now; } catch (_) {}
          }
        }, 2000);

        cfg.onState("listening", { reconnected: reconnects > 0, host: wasEu ? "eu" : "global", mimeType });
      };

      sock.onmessage = (e) => {
        if (userStopped || myAttempt !== attemptId || sock !== ws) return;
        let d;
        try { d = JSON.parse(e.data); } catch (_) { return; }
        if (d.type === "Error" || d.err_code || d.err_msg) {
          lastDgErr = String(d.description || d.err_msg || d.message || d.err_code || "Deepgram error");
          return;
        }
        if (d.type !== "Results") return;
        const alt = d.channel && d.channel.alternatives && d.channel.alternatives[0];
        if (!alt || alt.transcript == null) return;
        cfg.onTranscript({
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
        if (userStopped || myAttempt !== attemptId || sock !== ws) return;
        const code = ev && ev.code ? ev.code : 1006;
        const reason = (ev && ev.reason) || lastDgErr || (code === 1011 ? "Deepgram timeout (1011)" : `Stream closed (${code})`);
        handleDrop(code, reason, { wasEu });
      };
    }

    function stop() {
      if (userStopped) return;
      userStopped = true;
      active = false;
      attemptId += 1;
      teardownAttempt(true);
      releaseStream();
      cfg.onState("stopped", { manual: true });
    }

    function destroy() {
      stop();
      closeTimers.forEach((t) => clearTimeout(t));
      closeTimers = [];
    }

    return {
      start() {
        userStopped = false;
        reconnects = 0;
        forceGlobalWs = false;
        connect();
      },
      stop,
      destroy,
      isActive() { return !userStopped && (active || Boolean(ws) || Boolean(retryTimer)); }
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
