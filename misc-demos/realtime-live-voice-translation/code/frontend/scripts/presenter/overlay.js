(() => {
    const app = window.PresenterApp;
    const { refs } = app;
    const transcriptUi = window.RealtimeTranslationTranscript;

    // Floating subtitles: mirror the live transcript into a surface that stays
    // visible while the presenter works in OTHER browser tabs.
    //
    // Two transports, same payload:
    //   (a) Document Picture-in-Picture (Chromium 116+): a real always-on-top
    //       window, rendered DIRECTLY from this tab (no channel needed);
    //   (b) BroadcastChannel("rt-subtitles:<room>") + subtitles.html in a
    //       popup — the Safari/insecure-context fallback. Message events are
    //       NOT throttled in hidden tabs, unlike requestAnimationFrame.
    //
    // Strictly read-only: this module never touches micStream, MediaRecorder
    // or the WebSocket. It only reads app.transcript / app.state.
    const CHANNEL_PREFIX = "rt-subtitles:";
    const MAX_SEGMENTS = 30;

    const canPiP = "documentPictureInPicture" in window && window.isSecureContext;
    const canChannel = typeof window.BroadcastChannel === "function";

    // Translation-only preference. The PiP window has no storage of its own
    // (it is rendered from THIS document), so the flag lives here; the
    // subtitles.html popup reads the SAME key from its own localStorage. Every
    // access is guarded — a locked-down storage backend must not take the
    // overlay down with it.
    const PREF_KEY = "rt-subtitles-translation-only";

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
            // for this window's lifetime, it just does not persist.
        }
    }

    const overlay = {
        pipWindow: null,
        pipClosed: false,
        translationOnly: readTranslationOnlyPref(),
        // Sticky: a rejected requestWindow() (PiP disabled in the browser
        // settings, NotAllowedError, …) is remembered so later clicks open the
        // popup SYNCHRONOUSLY, inside their own user activation.
        pipBroken: false,
        pipRoot: null,
        pipCardEl: null,
        pipBannerEl: null,
        pipToggleEl: null,
        pipStub: null,
        themeObserver: null,
        channel: null,
        channelRoomId: "",
        lastRenderKey: ""
    };

    function canFloatSubtitles() {
        return canPiP || canChannel;
    }

    function currentRoomId() {
        // Same resolution order as updateRoomBadge(): state first, then the
        // room cookie — on a fresh reload state.roomId is still empty while the
        // cookie already names the room.
        const fromState = (app.state.roomId || "").trim();
        if (fromState) return fromState;
        try {
            return (decodeURIComponent(app.getCookie(app.ROOM_COOKIE_NAME) || "") || "").trim();
        } catch (error) {
            return "";
        }
    }

    function currentTargetLanguage() {
        return (refs.tgtLangEl?.value || "").trim();
    }

    // ---------------------------------------------------------------------
    // Translation-only mode: hide the original side of the card so the
    // translation gets the freed room. Class + label are re-derived from
    // state every time, so they can never drift apart.
    // ---------------------------------------------------------------------
    function applyTranslationOnly() {
        if (overlay.pipRoot) {
            overlay.pipRoot.classList.toggle("is-translation-only", overlay.translationOnly);
        }
        if (!overlay.pipToggleEl) return;
        overlay.pipToggleEl.classList.toggle("is-off", overlay.translationOnly);
        // Stable accessible name + aria-pressed that means "translation-only is
        // ON". A state-carrying label AND aria-pressed would contradict each
        // other, and a flipping label also resizes the pill under the pointer.
        overlay.pipToggleEl.setAttribute("aria-pressed", String(overlay.translationOnly));
        overlay.pipToggleEl.title = overlay.translationOnly
            ? "Show the original transcript"
            : "Hide the original transcript";
        const labelEl = overlay.pipToggleEl.querySelector(".overlay-toggle-label");
        if (labelEl) {
            labelEl.textContent = "Translation only";
        }
    }

    // Translation-only mode is meant to FILL the window: the text is scaled to
    // the height the card actually has, instead of leaving the top half empty.
    // Binary search over font-size using the pair box itself as the constraint;
    // the chips row keeps its natural height.
    const FIT_MIN_PX = 14;
    const FIT_MAX_PX = 120;

    function fitTranslationText(pairEl) {
        if (!pairEl) return;
        const copyEl = pairEl.querySelector(".pair-copy.translation");
        if (!copyEl) return;
        // Always clear first: in the two-column mode the CSS clamp is correct.
        copyEl.style.fontSize = "";
        if (!overlay.translationOnly) return;
        if (!pairEl.clientHeight) return;
        let lo = FIT_MIN_PX;
        let hi = FIT_MAX_PX;
        for (let i = 0; i < 7; i += 1) {
            const mid = (lo + hi) / 2;
            copyEl.style.fontSize = mid + "px";
            // scrollHeight reflects the overflowing content even with
            // overflow:hidden, so this is a real fit test, not a guess.
            if (pairEl.scrollHeight <= pairEl.clientHeight + 1) {
                lo = mid;
            } else {
                hi = mid;
            }
        }
        copyEl.style.fontSize = lo + "px";
    }

    function refitPiPTranslation() {
        if (!overlay.pipCardEl) return;
        fitTranslationText(overlay.pipCardEl.querySelector(".pair"));
    }

    function setTranslationOnly(value) {
        overlay.translationOnly = !!value;
        writeTranslationOnlyPref(overlay.translationOnly);
        applyTranslationOnly();
        refitPiPTranslation();
    }

    // ---------------------------------------------------------------------
    // Payload: DATA ONLY. Never an HTML string — the popup page rebuilds the
    // card with the shared builder, so the channel can never become an HTML
    // injection surface.
    // ---------------------------------------------------------------------
    function buildPayload() {
        const transcript = Array.isArray(app.transcript) ? app.transcript : [];
        return {
            type: "subtitle-state",
            roomId: currentRoomId(),
            sessionId: app.state.presenterClientSessionId || "",
            langSwitchPending: !!app.state.langSwitchPending,
            recordingState: app.state.recordingState || "idle",
            // targetLanguage for buildLiveCard, and the TRUE turn number: the
            // segment list is capped below, so segments.length is not it.
            tgt: currentTargetLanguage(),
            turnNumber: transcript.length,
            segments: transcript.slice(-MAX_SEGMENTS)
        };
    }

    function openChannel() {
        if (!canChannel) return null;
        const roomId = currentRoomId();
        if (!roomId) return null;
        if (overlay.channel && overlay.channelRoomId === roomId) return overlay.channel;
        closeChannel();
        try {
            overlay.channel = new BroadcastChannel(CHANNEL_PREFIX + roomId);
            overlay.channelRoomId = roomId;
            // A freshly opened subscriber asks for a snapshot: answer it, so an
            // idle session paints immediately instead of waiting for the next
            // segment.
            overlay.channel.onmessage = (event) => {
                if (event?.data?.type === "hello") publish();
            };
        } catch (error) {
            overlay.channel = null;
            overlay.channelRoomId = "";
            app.log("Floating subtitles: could not open the subtitle channel — " + (error?.message || error));
        }
        return overlay.channel;
    }

    function closeChannel() {
        if (!overlay.channel) return;
        try {
            overlay.channel.close();
        } catch (error) {
            // already closed
        }
        overlay.channel = null;
        overlay.channelRoomId = "";
    }

    // Synchronous on purpose: hidden-tab rAF is paused, so a deferred publish
    // would freeze the floating window exactly when it is being relied on.
    function publish() {
        if (!canFloatSubtitles()) return;
        const payload = buildPayload();

        if (overlay.pipWindow && !overlay.pipClosed) {
            renderIntoPiP(payload);
        }

        const channel = openChannel();
        if (!channel) return;
        try {
            channel.postMessage(payload);
        } catch (error) {
            app.log("Floating subtitles: could not publish the subtitle state — " + (error?.message || error));
        }
    }

    // ---------------------------------------------------------------------
    // Document Picture-in-Picture
    // ---------------------------------------------------------------------
    function copyStylesInto(pipWindow) {
        const doc = pipWindow.document;
        const base = document.baseURI;
        const head = doc.head || doc.documentElement.appendChild(doc.createElement("head"));
        Array.from(document.styleSheets).forEach((sheet) => {
            try {
                const cssText = Array.from(sheet.cssRules || []).map((rule) => rule.cssText).join("\n");
                const style = doc.createElement("style");
                style.textContent = cssText;
                head.appendChild(style);
            } catch (error) {
                // Cross-origin sheet: cssRules throws. Re-link it with an
                // ABSOLUTE href — the PiP document's base URL is not the
                // presenter page's, so a relative href would not resolve.
                if (!sheet.href) return;
                const link = doc.createElement("link");
                link.rel = "stylesheet";
                link.href = new URL(sheet.href, base).href;
                head.appendChild(link);
            }
        });
    }

    function syncPiPTheme() {
        if (!overlay.pipWindow || overlay.pipClosed) return;
        overlay.pipWindow.document.documentElement.dataset.theme =
            document.documentElement.dataset.theme || "dark";
    }

    function startThemeObserver() {
        stopThemeObserver();
        if (typeof MutationObserver !== "function") return;
        overlay.themeObserver = new MutationObserver(syncPiPTheme);
        overlay.themeObserver.observe(document.documentElement, {
            attributes: true,
            attributeFilter: ["data-theme"]
        });
    }

    function stopThemeObserver() {
        if (!overlay.themeObserver) return;
        overlay.themeObserver.disconnect();
        overlay.themeObserver = null;
    }

    // buildLiveCard calls shared.isLanguageSwitchPending(), which resolves
    // window.AttendeeApp || window.PresenterApp of the window it evaluates in.
    // The PiP document has neither, so install a stub BEFORE the first render
    // and keep its flag in sync on every publish.
    function installPiPStub(pipWindow) {
        const stub = { state: { langSwitchPending: false } };
        pipWindow.PresenterApp = stub;
        overlay.pipStub = stub;
        return stub;
    }

    function buildPiPDom(pipWindow) {
        const doc = pipWindow.document;
        if (!doc.body) return null;
        const root = doc.createElement("div");
        root.id = "subtitleRoot";
        root.className = "subtitle-overlay";

        const banner = doc.createElement("div");
        banner.className = "overlay-recording-banner";
        banner.textContent = "conversation recording in progress";

        const card = doc.createElement("div");
        card.className = "overlay-card";

        const toggle = doc.createElement("button");
        toggle.type = "button";
        toggle.className = "overlay-toggle";
        const toggleDot = doc.createElement("span");
        toggleDot.className = "overlay-toggle-dot";
        const toggleLabel = doc.createElement("span");
        toggleLabel.className = "overlay-toggle-label";
        toggle.appendChild(toggleDot);
        toggle.appendChild(toggleLabel);
        toggle.addEventListener("click", () => {
            setTranslationOnly(!overlay.translationOnly);
        });

        // Flow order matches subtitles.html: toggle, banner, card. The toggle is
        // an in-flow item (align-self: flex-end), not an overlay, so it can
        // never sit on top of the recording banner or the card's meta row.
        root.appendChild(toggle);
        root.appendChild(banner);
        root.appendChild(card);
        doc.body.className = "subtitles-page";
        doc.body.innerHTML = "";
        doc.body.appendChild(root);

        overlay.pipRoot = root;
        overlay.pipBannerEl = banner;
        overlay.pipCardEl = card;
        overlay.pipToggleEl = toggle;
        overlay.lastRenderKey = "";
        // The DOM is rebuilt on every attach: re-derive class and label from
        // state so a reopened window never shows a stale mode.
        applyTranslationOnly();
        return root;
    }

    function renderKeyFor(payload, items) {
        const item = items.length ? items[items.length - 1] : null;
        if (!item) return "empty";
        return [
            items.length,
            payload.turnNumber || 0,
            payload.tgt || "",
            payload.langSwitchPending ? 1 : 0,
            item.segment_id || "",
            item.revision || 0,
            item.status || "",
            item.is_final ? 1 : 0,
            item.src || "",
            item.tgt || "",
            item.ts_ms || 0,
            item.original || "",
            item.translation || ""
        ].join("\u0001");
    }

    function renderIntoPiP(payload) {
        const pipWindow = overlay.pipWindow;
        if (!pipWindow || overlay.pipClosed) return;
        if (!overlay.pipRoot || !pipWindow.document.contains(overlay.pipRoot)) {
            buildPiPDom(pipWindow);
        }

        const items = Array.isArray(payload.segments) ? payload.segments : [];
        const item = items.length ? items[items.length - 1] : null;
        const recording = payload.recordingState === "recording";

        if (overlay.pipBannerEl) {
            overlay.pipBannerEl.classList.toggle("is-visible", recording);
        }
        if (overlay.pipStub) {
            overlay.pipStub.state.langSwitchPending = !!payload.langSwitchPending;
        }

        const key = renderKeyFor(payload, items) + (recording ? "|rec" : "|idle");
        if (key === overlay.lastRenderKey) return;
        overlay.lastRenderKey = key;

        if (!overlay.pipCardEl) return;
        if (!item) {
            overlay.pipCardEl.innerHTML = '<p class="overlay-notice">Waiting for the first turn…</p>';
            return;
        }
        // buildLiveCard returns escaped HTML (shared.escapeHtml internally);
        // inserting it is the same path the main transcript uses.
        overlay.pipCardEl.innerHTML = transcriptUi.buildLiveCard(item, {
            variant: "latest",
            turnNumber: payload.turnNumber || items.length,
            targetLanguage: payload.tgt || ""
        });
        // Translation-only fills the window: size the text to the card it got.
        refitPiPTranslation();
    }

    function teardownPiP() {
        stopThemeObserver();
        overlay.pipClosed = true;
        overlay.pipWindow = null;
        overlay.pipRoot = null;
        overlay.pipCardEl = null;
        overlay.pipBannerEl = null;
        overlay.pipToggleEl = null;
        overlay.pipStub = null;
        overlay.lastRenderKey = "";
        // Re-arm the button; channel publishing keeps running for the popup.
        if (refs.floatSubtitlesBtn && canFloatSubtitles()) {
            refs.floatSubtitlesBtn.disabled = false;
        }
    }

    function attachPiP(pipWindow) {
        overlay.pipWindow = pipWindow;
        overlay.pipClosed = false;
        overlay.lastRenderKey = "";
        pipWindow.document.title = "Live subtitles";
        copyStylesInto(pipWindow);
        syncPiPTheme();
        installPiPStub(pipWindow);
        buildPiPDom(pipWindow);
        startThemeObserver();
        pipWindow.addEventListener("resize", refitPiPTranslation);
        pipWindow.addEventListener("pagehide", teardownPiP);
        publish();
    }

    async function openPictureInPicture() {
        const api = window.documentPictureInPicture;
        try {
            if (api.window) {
                try {
                    api.window.close();
                } catch (error) {
                    // already gone
                }
            }
            const pipWindow = await api.requestWindow({ width: 560, height: 220 });
            attachPiP(pipWindow);
            return true;
        } catch (error) {
            // Remember the failure: the popup fallback runs AFTER this await,
            // so its transient user activation is already spent and the popup
            // blocker drops the window. The NEXT click takes the synchronous
            // popup path in openFloatingSubtitles() instead.
            overlay.pipBroken = true;
            app.log("Floating subtitles: Document Picture-in-Picture refused ("
                + (error?.name || "error") + ": " + (error?.message || error)
                + ") — falling back to a popup window.");
            return false;
        }
    }

    // ---------------------------------------------------------------------
    // Popup fallback (Safari / insecure context)
    // ---------------------------------------------------------------------
    function openPopupWindow() {
        const url = new URL("subtitles.html", location.href);
        url.searchParams.set("room", currentRoomId());
        return window.open(url.toString(), "rt-subtitles", "popup,width=560,height=220") || null;
    }

    // afterFailedPip: this call is the post-requestWindow() path of the SAME
    // click, whose user activation the failed attempt already spent — so a
    // dropped popup is expected there and the remedy is a second click, not a
    // browser setting. False means the purely-synchronous path (PiP
    // unavailable from the start, or pipBroken set before this click).
    function openPopupFallback(afterFailedPip) {
        if (!canChannel) {
            // Theoretical: canFloatSubtitles() is true while BroadcastChannel
            // is missing, i.e. PiP is the only transport and its failure has
            // already set pipBroken — the popup then has no way to receive
            // the transcript.
            app.log("Floating subtitles: this browser has no BroadcastChannel — the subtitle popup cannot receive the transcript.");
            return false;
        }
        if (!currentRoomId()) {
            app.log("Floating subtitles: no room yet — connect to a room first.");
            return false;
        }
        // Called synchronously from the click handler when PiP is unavailable,
        // so the popup blocker sees the user activation.
        const popup = openPopupWindow();
        if (!popup) {
            app.log(afterFailedPip
                ? "Floating subtitles: the subtitle window did not open on this click — click the button again to open the subtitle window."
                : "Floating subtitles: the browser blocked the subtitle popup — allow popups for this site.");
            return false;
        }
        try {
            popup.focus();
        } catch (error) {
            // focus is best-effort
        }
        publish();
        return true;
    }

    // ---------------------------------------------------------------------
    // Button
    // ---------------------------------------------------------------------
    function applyButtonState() {
        const btn = refs.floatSubtitlesBtn;
        if (!btn) return;
        if (!canFloatSubtitles()) {
            btn.disabled = true;
            btn.title = "Floating subtitles need Document Picture-in-Picture or BroadcastChannel support";
            return;
        }
        // After a refused requestWindow() the button drives the POPUP, so the
        // label says so instead of promising a PiP window that cannot open.
        const usePopup = !canPiP || overlay.pipBroken;
        btn.disabled = false;
        btn.textContent = usePopup ? "Open subtitle window" : "Float subtitles";
        btn.title = usePopup
            ? "Open the live transcript in a small window that stays on top"
            : "Keep the live transcript visible in a floating window while you work in other tabs";
    }

    async function openFloatingSubtitles() {
        if (!canFloatSubtitles()) return;
        const btn = refs.floatSubtitlesBtn;
        if (btn) btn.disabled = true;
        // Captured BEFORE the attempt: a refused requestWindow() sets
        // pipBroken itself, so reading it afterwards cannot tell the
        // first-click failure apart from an already-broken PiP.
        const attemptedPip = canPiP && !overlay.pipBroken;
        try {
            if (attemptedPip) {
                // requestWindow() needs transient user activation: nothing is
                // awaited before this call.
                const opened = await openPictureInPicture();
                if (opened) return;
            }
            // After a PiP failure (overlay.pipBroken) no await has run yet, so
            // this runs SYNCHRONOUSLY inside the click's user activation and
            // the popup blocker lets the window through. On the first click it
            // runs after the await above — best-effort only, which is exactly
            // why the flag exists.
            openPopupFallback(attemptedPip);
        } finally {
            if (btn && canFloatSubtitles()) applyButtonState();
        }
    }

    // ---------------------------------------------------------------------
    // Wrappers (never edits to the wrapped modules).
    //
    // renderTranscriptView is the choke point for live transcript changes and
    // syncPresenterRecordingUI for the recording banner — a CONSENT surface,
    // so it must be mirrored into the floating window.
    //
    // applySnapshotSegments / resetUIAndContext are wrapped too because they
    // call the MODULE-LOCAL renderTranscriptView inside transcript.js, which
    // the two hooks above cannot see: without them a reconnect snapshot or a
    // "Clear session" would leave the floating window showing stale turns.
    // ---------------------------------------------------------------------
    const WRAPPED_METHODS = [
        "renderTranscriptView",
        "syncPresenterRecordingUI",
        "applySnapshotSegments",
        "resetUIAndContext"
    ];

    function installWrappers() {
        WRAPPED_METHODS.forEach((name) => {
            const original = app[name];
            if (typeof original !== "function" || original.__floatingSubtitlesWrapped) return;
            const wrapped = function wrappedPresenterMethod() {
                original.apply(this, arguments);
                publish();
            };
            wrapped.__floatingSubtitlesWrapped = true;
            app[name] = wrapped;
        });
    }

    installWrappers();
    applyButtonState();

    if (refs.floatSubtitlesBtn) {
        refs.floatSubtitlesBtn.addEventListener("click", () => {
            openFloatingSubtitles();
        });
    }

    // The popup writes the same key from its own document; adopt it so both
    // surfaces follow one preference. A storage event never fires in the
    // document that made the change, so this only mirrors the OTHER surface.
    window.addEventListener("storage", (event) => {
        if (event.key !== PREF_KEY) return;
        overlay.translationOnly = event.newValue === "1";
        applyTranslationOnly();
    });

    window.addEventListener("pagehide", () => {
        stopThemeObserver();
        closeChannel();
    });

    Object.assign(app, {
        openFloatingSubtitles,
        publishSubtitleState: publish,
        canFloatSubtitles
    });
})();
