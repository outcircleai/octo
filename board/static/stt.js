/* Octo Slim Live STT Client: Deepgram WebSocket (+ Web Speech API fallback when Deepgram is unset). */
((root) => {
  "use strict";

  const ALLOWED_WS_RE = /^wss:\/\/api(?:\.eu)?\.deepgram\.com\/v1\/listen$/;

  function pickMimeType() {
    if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") return "";
    for (const m of ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"]) {
      try {
        if (MediaRecorder.isTypeSupported(m)) return m;
      } catch (_) {}
    }
    return "";
  }

  function createDictation(opts) {
    const onState = opts.onState || (() => {});
    const onFinal = opts.onFinal || (() => {});
    const onInterim = opts.onInterim || (() => {});
    const onError = opts.onError || (() => {});
    const isDeepgramEnabled = opts.isDeepgramEnabled || (() => true);

    let active = false;
    let connecting = false;
    let stopping = false;
    let gen = 0;
    let ws = null;
    let mr = null;
    let stream = null;
    let kaTimer = null;
    let stopTimer = null;
    let recog = null;

    function cleanup(stateName = "idle") {
      gen++;
      active = false;
      connecting = false;
      stopping = false;
      if (kaTimer) { clearInterval(kaTimer); kaTimer = null; }
      if (stopTimer) { clearTimeout(stopTimer); stopTimer = null; }
      try { if (mr && mr.state !== "inactive") mr.stop(); } catch (_) {}
      mr = null;
      if (stream) {
        try { stream.getTracks().forEach((t) => t.stop()); } catch (_) {}
        stream = null;
      }
      if (ws) {
        try { ws.onclose = ws.onerror = ws.onmessage = null; ws.close(); } catch (_) {}
        ws = null;
      }
      if (recog) {
        try { recog.onend = recog.onerror = recog.onresult = null; recog.stop(); } catch (_) {}
        recog = null;
      }
      onInterim("");
      onState(stateName);
    }

    function startBrowserFallback(myGen) {
      if (myGen !== gen || stopping) { cleanup("idle"); return; }
      const SR = root.SpeechRecognition || root.webkitSpeechRecognition;
      if (!SR) {
        cleanup("error");
        onError("Diktat nicht verfügbar (weder Deepgram konfiguriert noch Browser-Spracherkennung).");
        return;
      }
      recog = new SR();
      recog.lang = "de-DE";
      recog.continuous = true;
      recog.interimResults = true;
      recog.onresult = (ev) => {
        if (myGen !== gen) return;
        let interim = "";
        for (let i = ev.resultIndex; i < ev.results.length; i++) {
          const txt = String(ev.results[i][0].transcript || "").trim();
          if (!txt) continue;
          if (ev.results[i].isFinal) onFinal(txt);
          else interim += (interim ? " " : "") + txt;
        }
        onInterim(interim);
      };
      recog.onerror = (ev) => {
        if (myGen !== gen) return;
        cleanup("error");
        onError(`Spracherkennung: ${ev.error || "Fehler"}`);
      };
      recog.onend = () => {
        if (myGen === gen && active && !stopping) cleanup("idle");
      };
      try {
        recog.start();
        connecting = false;
        active = true;
        onState("live-browser");
      } catch (err) {
        cleanup("error");
        onError(`Spracherkennung-Start fehlgeschlagen: ${err.message}`);
      }
    }

    async function start() {
      if (active || connecting) return;
      const myGen = ++gen;
      connecting = true;
      stopping = false;
      onState("connecting");
      if (!isDeepgramEnabled()) {
        startBrowserFallback(myGen);
        return;
      }
      let tokenData = null;
      try {
        const res = await fetch("/api/dg-token", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: "{}" });
        if (myGen !== gen || stopping) { if (myGen === gen) cleanup("idle"); return; }
        if (res.status === 401) { window.location.reload(); return; }
        if (res.status === 503) {
          startBrowserFallback(myGen);
          return;
        }
        tokenData = await res.json().catch(() => ({}));
        if (myGen !== gen || stopping) { if (myGen === gen) cleanup("idle"); return; }
        if (!res.ok || !tokenData.token) throw new Error(tokenData.error || `HTTP ${res.status}`);
      } catch (err) {
        const show = myGen === gen && !stopping;
        if (myGen === gen) cleanup(show ? "error" : "idle");
        if (show) onError(`Diktat-Token fehlgeschlagen: ${err.message}`);
        return;
      }

      const wsBase = String(tokenData.ws_url || "").trim();
      if (!ALLOWED_WS_RE.test(wsBase)) {
        if (myGen === gen) { cleanup("error"); onError("Ungültiger Deepgram-Endpunkt."); }
        return;
      }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        if (myGen === gen) { cleanup("error"); onError("Mikrofon in diesem Browser nicht verfügbar (HTTPS erforderlich)."); }
        return;
      }

      try {
        const gotStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
        if (myGen !== gen || stopping) {
          try { gotStream.getTracks().forEach((t) => t.stop()); } catch (_) {}
          if (myGen === gen) cleanup("idle");
          return;
        }
        stream = gotStream;
      } catch (err) {
        const show = myGen === gen && !stopping;
        if (myGen === gen) cleanup(show ? "error" : "idle");
        if (show) onError(`Mikrofon-Zugriff abgelehnt: ${err.message}`);
        return;
      }

      const qs = new URLSearchParams({
        model: "nova-3",
        language: "multi",
        smart_format: "true",
        interim_results: "true",
        endpointing: "1400",
        mip_opt_out: "true",
      });
      try {
        ws = new WebSocket(`${wsBase}?${qs.toString()}`, ["bearer", tokenData.token]);
      } catch (err) {
        if (myGen === gen) { cleanup("error"); onError(`WebSocket-Fehler: ${err.message}`); }
        return;
      }

      ws.onopen = () => {
        if (myGen !== gen || stopping || !stream) { if (myGen === gen) cleanup("idle"); return; }
        const mime = pickMimeType();
        try {
          mr = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
          mr.ondataavailable = (ev) => {
            if (myGen === gen && ev.data && ev.data.size > 0 && ws && ws.readyState === WebSocket.OPEN) {
              ws.send(ev.data);
            }
          };
          mr.onstop = () => {
            if (myGen === gen && stopping && ws && ws.readyState === WebSocket.OPEN) {
              try { ws.send(JSON.stringify({ type: "CloseStream" })); } catch (_) {}
            }
          };
          mr.start(250);
        } catch (err) {
          cleanup("error");
          onError(`Audio-Aufnahme fehlgeschlagen: ${err.message}`);
          return;
        }
        connecting = false;
        active = true;
        onState("live");
        kaTimer = setInterval(() => {
          if (myGen === gen && ws && ws.readyState === WebSocket.OPEN) {
            try { ws.send(JSON.stringify({ type: "KeepAlive" })); } catch (_) {}
          }
        }, 5000);
      };

      ws.onmessage = (ev) => {
        if (myGen !== gen) return;
        try {
          const data = JSON.parse(ev.data);
          const alt = data && data.channel && data.channel.alternatives && data.channel.alternatives[0];
          const txt = alt ? String(alt.transcript || "").trim() : "";
          if (!txt) return;
          if (data.is_final) {
            onInterim("");
            onFinal(txt);
          } else {
            onInterim(txt);
          }
        } catch (_) {}
      };

      ws.onerror = () => {
        if (myGen !== gen) return;
        const show = !stopping;
        cleanup(show ? "error" : "idle");
        if (show) onError("Deepgram-Verbindung unterbrochen.");
      };
      ws.onclose = (ev) => {
        if (myGen !== gen) return;
        const abnormal = !stopping && ev && ev.code && ev.code !== 1000 && ev.code !== 1005;
        cleanup(abnormal ? "error" : "idle");
        if (abnormal) onError(`Deepgram-Verbindung getrennt (Code ${ev.code}).`);
      };
    }

    function stop(immediate = false) {
      if (!active && !connecting && !ws && !recog) return;
      if (immediate) { cleanup("idle"); return; }
      if (stopping) return;
      stopping = true;
      if (recog || (connecting && (!ws || ws.readyState !== WebSocket.OPEN))) {
        cleanup("idle");
        return;
      }
      onState("stopping");
      if (mr && mr.state !== "inactive") {
        try { mr.stop(); } catch (_) {
          if (ws && ws.readyState === WebSocket.OPEN) { try { ws.send(JSON.stringify({ type: "CloseStream" })); } catch (__) {} }
        }
      } else if (ws && ws.readyState === WebSocket.OPEN) {
        try { ws.send(JSON.stringify({ type: "CloseStream" })); } catch (_) {}
      }
      stopTimer = setTimeout(() => cleanup("idle"), 900);
    }

    return {
      isActive: () => active || connecting,
      toggle: () => ((active || connecting) ? stop() : start()),
      stop,
    };
  }

  root.OctoSTT = { createDictation };
})(window);
