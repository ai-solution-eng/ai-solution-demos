(() => {
    const app = window.PresenterApp || (window.PresenterApp = {});
    if (!app.state) app.state = { langSwitchPending: false };
    const shared = window.RealtimeTranslationShared;
    const transcriptUi = window.RealtimeTranslationTranscript;
    const sharedModulesReady = !!shared && !!transcriptUi;

    // Subtitle window page: the Safari / insecure-context fallback surface.
    // It is a pure SUBSCRIBER — it never talks to the backend, never opens a
    // WebSocket and never touches media. Everything it shows arrives as DATA
    // on BroadcastChannel("rt-subtitles:<room>") and is rendered here with the
    // shared builder (so no HTML ever crosses the channel).
    const CHANNEL_PREFIX = "rt-subtitles:";
    const roomId = (new URLSearchParams(window.location.search).get("room") || "").trim();

    // Translation-only preference. Duplicated from the PiP module on purpose:
    // this is a SEPARATE document with no shared module, so the two surfaces
    // agree only through localStorage. Every access is guarded — a locked-down
    // storage backend must not take the subtitle surface down with it.
    const PREF_KEY = "rt-subtitles-translation-only";

    const bannerEl = document.getElementById("subtitleBanner");
    const cardEl = document.getElementById("subtitleCard");
    const statusEl = document.getElementById("subtitleStatus");
    const rootEl = document.getElementById("subtitleRoot");
    const toggleBtn = document.getElementById("subtitleToggleBtn");
    const toggleLabelEl = document.getElementById("subtitleToggleLabel");

    function readTranslationOnlyPref() {
        try {
            return localStorage.getItem(PREF_KEY) === "1";
        } catch (error) {
            return false;
        }
    }

    function writeTranslationOnlyPref(value) {
        try {
            localStorage.setItem(PREF_KEY, value ? "1" : "0");
        } catch (error) {
            // Storage unavailable (private mode, quota): the toggle still works
            // for this page's lifetime, it just does not persist.
        }
    }

    const page = {
        channel: null,
        sessionId: "",
        sawSnapshot: false,
        conflict: false,
        lastKey: "",
        translationOnly: readTranslationOnlyPref()
    };

    // Class + label are re-derived from state every time, so they can never
    // drift apart (same contract as the PiP module).
    function applyTranslationOnly() {
        if (!rootEl || !toggleBtn) return;
        rootEl.classList.toggle("is-translation-only", page.translationOnly);
        toggleBtn.classList.toggle("is-off", page.translationOnly);
        // Stable accessible name + aria-pressed meaning "translation-only is ON"
        // (a flipping label plus aria-pressed would contradict each other).
        toggleBtn.setAttribute("aria-pressed", String(page.translationOnly));
        toggleBtn.title = page.translationOnly
            ? "Show the original transcript"
            : "Hide the original transcript";
    }

    // Translation-only fills the window: scale the text to the card height
    // (binary search on font-size, chips row keeps its natural height).
    const FIT_MIN_PX = 14;
    const FIT_MAX_PX = 120;

    function fitTranslationText(pairEl) {
        if (!pairEl) return;
        const copyEl = pairEl.querySelector(".pair-copy.translation");
        if (!copyEl) return;
        copyEl.style.fontSize = "";
        if (!page.translationOnly) return;
        if (!pairEl.clientHeight) return;
        let lo = FIT_MIN_PX;
        let hi = FIT_MAX_PX;
        for (let i = 0; i < 7; i += 1) {
            const mid = (lo + hi) / 2;
            copyEl.style.fontSize = mid + "px";
            if (pairEl.scrollHeight <= pairEl.clientHeight + 1) {
                lo = mid;
            } else {
                hi = mid;
            }
        }
        copyEl.style.fontSize = lo + "px";
    }

    function refitTranslation() {
        if (!cardEl) return;
        fitTranslationText(cardEl.querySelector(".pair"));
    }

    function setTranslationOnly(value) {
        page.translationOnly = !!value;
        writeTranslationOnlyPref(page.translationOnly);
        applyTranslationOnly();
        refitTranslation();
    }

    function setStatus(text) {
        if (statusEl) statusEl.textContent = text;
    }

    function renderNotice(title, hint) {
        if (!cardEl) return;
        // This must also work when the shared modules failed to load — that is
        // one of the states it reports — so it cannot depend on shared.escapeHtml.
        if (!sharedModulesReady) {
            cardEl.textContent = [title, hint].filter(Boolean).join(" — ");
            return;
        }
        cardEl.innerHTML = `<p class="overlay-notice">${shared.escapeHtml(title)}</p>`
            + (hint ? `<p class="overlay-hint">${shared.escapeHtml(hint)}</p>` : "");
    }

    function renderKeyFor(payload, item) {
        return [
            payload.turnNumber || 0,
            payload.tgt || "",
            payload.langSwitchPending ? 1 : 0,
            payload.recordingState || "",
            item ? (item.segment_id || "") : "empty",
            item ? (item.revision || 0) : 0,
            item ? (item.status || "") : "",
            item ? (item.is_final ? 1 : 0) : 0,
            item ? (item.ts_ms || 0) : 0,
            item ? (item.original || "") : "",
            item ? (item.translation || "") : ""
        ].join("\u0001");
    }

    function render(payload) {
        const segments = Array.isArray(payload.segments) ? payload.segments : [];
        const item = segments.length ? segments[segments.length - 1] : null;

        // buildLiveCard reads the language-switch flag off window.PresenterApp
        // of THIS window — keep the local stub in sync before building.
        app.state.langSwitchPending = !!payload.langSwitchPending;

        if (bannerEl) {
            bannerEl.classList.toggle("is-visible", payload.recordingState === "recording");
        }

        const key = renderKeyFor(payload, item);
        if (key === page.lastKey) return;

        if (!item) {
            renderNotice("Waiting for the first turn…", "");
            page.lastKey = key;
            return;
        }
        if (!cardEl) return;
        // lastKey is set only AFTER a successful render: memoizing a build that
        // threw would silently skip the retry of an identical payload.
        let html;
        try {
            html = transcriptUi.buildLiveCard(item, {
                variant: "latest",
                turnNumber: payload.turnNumber || segments.length,
                targetLanguage: payload.tgt || ""
            });
        } catch (error) {
            console.error("Subtitle card render failed:", error);
            return;
        }
        cardEl.innerHTML = html;
        page.lastKey = key;
        refitTranslation();
    }

    function handleMessage(event) {
        const payload = event?.data;
        if (!payload || payload.type !== "subtitle-state") return;
        if (roomId && payload.roomId && payload.roomId !== roomId) return;

        if (!page.sawSnapshot) {
            page.sawSnapshot = true;
            page.sessionId = payload.sessionId || "";
            page.conflict = false;
            setStatus("Live");
            render(payload);
            return;
        }

        // Adopt the id the first time the presenter actually has one: a first
        // snapshot can legitimately arrive before the presenter assigned an id,
        // and leaving page.sessionId at "" would disable the conflict guard for
        // the rest of the page's life.
        if (!page.sessionId && payload.sessionId) {
            page.sessionId = payload.sessionId;
        }

        // Only a genuine id CHANGE counts: an absent id on either side (a
        // presenter that has not assigned one yet) must not fake a conflict.
        if (payload.sessionId && page.sessionId && payload.sessionId !== page.sessionId) {
            // Two presenter tabs publishing into one room: refuse to flip
            // between them. Show it plainly and wait for the original
            // session (or a reload) instead of rendering a mixed stream.
            if (!page.conflict) {
                page.conflict = true;
                page.lastKey = "";
                setStatus("Presenter session changed");
                renderNotice("Presenter session changed",
                    "Another presenter tab is publishing to this room. Close it, or reopen this window from the active tab.");
            }
            return;
        }

        if (page.conflict) {
            page.conflict = false;
            page.lastKey = "";
            setStatus("Live");
        }
        render(payload);
    }

    function sendHello() {
        if (!page.channel) return;
        try {
            page.channel.postMessage({ type: "hello" });
        } catch (error) {
            // The presenter will publish on its next transcript update anyway.
        }
    }

    function subscribe() {
        if (!sharedModulesReady) {
            setStatus("Load error");
            renderNotice("The shared transcript modules did not load",
                "Reload this window. If it persists, the deployment is serving a stale script.");
            return;
        }
        if (!roomId) {
            setStatus("No room");
            renderNotice("No room code",
                "Open this window from the presenter page — it passes the room code in the URL.");
            return;
        }
        if (typeof window.BroadcastChannel !== "function") {
            setStatus("Unsupported");
            renderNotice("This browser cannot receive live subtitles",
                "BroadcastChannel is not available here. Use a Chromium-based browser for the floating window.");
            return;
        }
        try {
            page.channel = new BroadcastChannel(CHANNEL_PREFIX + roomId);
        } catch (error) {
            setStatus("Channel error");
            renderNotice("Could not open the subtitle channel", String(error?.message || error));
            return;
        }
        page.channel.onmessage = handleMessage;
        setStatus("Waiting for the presenter…");
        renderNotice("Waiting for the presenter…", "Live subtitles appear as soon as the next turn is transcribed.");
        sendHello();
    }

    if (toggleBtn) {
        toggleBtn.addEventListener("click", () => {
            setTranslationOnly(!page.translationOnly);
        });
    }

    // The PiP window writes the same key from the presenter document; adopt it
    // so both surfaces follow one preference. A storage event never fires in
    // the document that made the change, so this only mirrors the OTHER one.
    window.addEventListener("storage", (event) => {
        if (event.key !== PREF_KEY) return;
        page.translationOnly = event.newValue === "1";
        applyTranslationOnly();
    });

    window.addEventListener("resize", refitTranslation);

    window.addEventListener("pagehide", () => {
        if (!page.channel) return;
        try {
            page.channel.close();
        } catch (error) {
            // already closed
        }
        page.channel = null;
    });

    // Safari may serve this page from the back/forward cache: pagehide fires
    // without an unload, so the restored page would sit frozen on its last
    // card while still claiming to be live. Re-subscribe and re-sync from the
    // next snapshot instead of trusting pre-freeze state.
    window.addEventListener("pageshow", (event) => {
        if (!event?.persisted && page.channel) return;
        page.sawSnapshot = false;
        page.conflict = false;
        page.lastKey = "";
        if (page.channel) return;
        setStatus("Reconnecting…");
        subscribe();
    });

    // Paint the restored preference before the first payload arrives.
    applyTranslationOnly();
    subscribe();
})();
