/* Octo Slim STT Client: vendor-neutral browser Web Speech API dictation (zero third-party lock-in). */
((root) => {
  "use strict";

  function createDictation(opts) {
    const onState = opts.onState || (() => {});
    const onFinal = opts.onFinal || (() => {});
    const onInterim = opts.onInterim || (() => {});
    const onError = opts.onError || (() => {});

    let active = false;
    let connecting = false;
    let stopping = false;
    let gen = 0;
    let recog = null;

    function cleanup(stateName = "idle") {
      gen++;
      active = false;
      connecting = false;
      stopping = false;
      if (recog) {
        try { recog.onend = recog.onerror = recog.onresult = null; recog.stop(); } catch (_) {}
        recog = null;
      }
      onInterim("");
      onState(stateName);
    }

    function start() {
      if (active || connecting) return;
      const myGen = ++gen;
      connecting = true;
      stopping = false;
      onState("connecting");
      const SR = root.SpeechRecognition || root.webkitSpeechRecognition;
      if (!SR) {
        cleanup("error");
        onError("Speech recognition is not available in this browser.");
        return;
      }
      recog = new SR();
      recog.lang = (root.navigator && root.navigator.language) || "en-US";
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
        onError(`Speech recognition: ${ev.error || "error"}`);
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
        onError(`Failed to start speech recognition: ${err.message}`);
      }
    }

    function stop() {
      if (!active && !connecting && !recog) return;
      stopping = true;
      cleanup("idle");
    }

    return {
      isActive: () => active || connecting,
      toggle: () => ((active || connecting) ? stop() : start()),
      stop,
    };
  }

  root.OctoSTT = { createDictation };
})(window);
