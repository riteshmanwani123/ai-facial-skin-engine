/* clarity-net.js — one place that makes every /api call forgiving. Loaded first on every page.

   * Retries when the server is waking up or briefly unavailable (HTTP 429/502/503/504, or no network at all), but only
     when that cannot do anything twice: reads always; writes only when the gateway says the request never reached the app
     (response header x-clarity-retry: safe).
   * Shows a small "waking up" notice while it waits, so a cold start looks like waiting, not like an error.
   * Always hands the page a response whose body is valid JSON ({detail: "..."}) — a plain-text or HTML error body
     would otherwise make response.json() throw (Safari: "The string did not match the expected pattern").
   Only same-origin /api/ requests are touched. */
(function () {
    if (window.__clarityNet) return;
    window.__clarityNet = true;
    const realFetch = window.fetch.bind(window);
    const RETRY_STATUS = new Set([429, 502, 503, 504]);
    const MAX_ATTEMPTS = 10;
    const MAX_TOTAL_MS = 210000;   // a cold backend can take two minutes or more to boot
    const sleep = ms => new Promise(r => setTimeout(r, ms));

    let banner = null, waiting = 0;
    function showBanner(text) {
        if (!document.body) return;
        if (!banner) {
            banner = document.createElement('div');
            banner.setAttribute('role', 'status');
            banner.style.cssText = 'visibility:visible;position:fixed;left:50%;top:12px;transform:translateX(-50%);z-index:99999;max-width:92vw;' +
                'background:#1a1a1a;color:#fff;font:13px/1.4 Inter,system-ui,sans-serif;padding:10px 16px;border-radius:6px;' +
                'box-shadow:0 4px 18px rgba(0,0,0,.25);display:flex;gap:10px;align-items:center';
            banner.innerHTML = '<span style="width:14px;height:14px;border:2px solid #fff;border-top-color:transparent;border-radius:50%;' +
                'display:inline-block;animation:clarityspin .8s linear infinite"></span><span></span>';
            const st = document.createElement('style');
            st.textContent = '@keyframes clarityspin{to{transform:rotate(360deg)}}';
            document.head.appendChild(st);
            document.body.appendChild(banner);
        }
        banner.lastChild.textContent = text;
        banner.style.display = 'flex';
    }
    function hideBanner() { if (banner && !waiting) banner.style.display = 'none'; }

    function json(status, detail) {
        return new Response(JSON.stringify({ detail }), { status, headers: { 'Content-Type': 'application/json' } });
    }

    // Make a non-JSON error body JSON, keeping any useful message.
    async function normalise(resp) {
        if (resp.ok) return resp;
        const type = (resp.headers.get('content-type') || '').toLowerCase();
        if (type.includes('json')) return resp;
        let text = '';
        try { text = (await resp.clone().text()).slice(0, 200); } catch (e) { /* ignore */ }
        const friendly = resp.status === 413 ? 'The photos are too large to send. Please retake them or use a smaller photo.'
            : RETRY_STATUS.has(resp.status) ? 'The clinic server is busy. Please try again in a moment.'
            : (text && !/^\s*</.test(text) ? text : 'Something went wrong (' + resp.status + '). Please try again.');
        return json(resp.status, friendly);
    }

    window.fetch = async function (input, init) {
        let path = '';
        try { path = new URL(typeof input === 'string' ? input : input.url, location.href); } catch (e) { return realFetch(input, init); }
        if (path.origin !== location.origin || !path.pathname.startsWith('/api/')) return realFetch(input, init);
        const method = String((init && init.method) || (typeof input !== 'string' && input.method) || 'GET').toUpperCase();
        const isRead = method === 'GET' || method === 'HEAD';
        const t0 = Date.now();
        let announced = false;
        for (let attempt = 1; ; attempt++) {
            let resp = null;
            try { resp = await realFetch(input, init); } catch (e) { resp = null; }
            const safe = resp ? (isRead || resp.headers.get('x-clarity-retry') === 'safe') : isRead;
            const retryable = resp ? (RETRY_STATUS.has(resp.status) && safe) : safe;
            if (retryable && attempt < MAX_ATTEMPTS && Date.now() - t0 < MAX_TOTAL_MS) {
                if (!announced) { announced = true; waiting++; }
                showBanner(attempt < 3 ? 'Connecting to the clinic server…' : 'Waking up the clinic server — this can take up to a minute the first time.');
                await sleep(Math.min(1000 * attempt, 6000));
                continue;
            }
            if (announced) { waiting--; hideBanner(); }
            if (!resp) return json(503, 'We could not reach the server. Please check your connection and try again.');
            return normalise(resp);
        }
    };
})();
