/* New-order alerts on admin pages: a badge on "Orders", the count in the tab title, and
   (when switched on with the bell button) a sound and a phone/computer notification.
   Asks the server every 30 seconds; only one open tab plays the sound for each order. */
(function () {
    'use strict';
    var btn = document.getElementById('orderSound');
    if (!btn || !window.fetch) return;
    var url = btn.getAttribute('data-summary-url');
    var badge = document.getElementById('ordersBadge');
    var returnsBadge = document.getElementById('returnsBadge');
    var reviewsBadge = document.getElementById('reviewsBadge');
    var baseTitle = document.title;
    var known = null;          // what we saw last time: {last, to_handle}
    var audio = null;
    var timer = null;

    function store(key, value) {
        try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); } catch (e) { return null; }
    }
    function soundOn() { return store('orderSound') === '1'; }

    function showButton() {
        var on = soundOn();
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        btn.title = on ? 'Sound for new orders: on (click to turn off)' : 'Sound for new orders: off (click to turn on)';
        btn.querySelector('i').className = 'fas ' + (on ? 'fa-bell' : 'fa-bell-slash');
        btn.classList.toggle('is-on', on);
    }

    function chime() {
        try {
            audio = audio || new (window.AudioContext || window.webkitAudioContext)();
            if (audio.state === 'suspended') audio.resume();
            [[880, 0], [1320, 0.18]].forEach(function (n) {
                var o = audio.createOscillator(), g = audio.createGain(), t = audio.currentTime + n[1];
                o.type = 'sine'; o.frequency.value = n[0];
                g.gain.setValueAtTime(0.0001, t);
                g.gain.exponentialRampToValueAtTime(0.25, t + 0.02);
                g.gain.exponentialRampToValueAtTime(0.0001, t + 0.35);
                o.connect(g); g.connect(audio.destination); o.start(t); o.stop(t + 0.4);
            });
        } catch (e) { /* no sound on this browser */ }
    }

    function toast(data) {
        var old = document.getElementById('orderToast');
        if (old) old.remove();
        var el = document.createElement('div');
        el.id = 'orderToast'; el.className = 'order-toast'; el.setAttribute('role', 'status');
        var a = document.createElement('a');
        a.href = data.orders_url;
        a.innerHTML = '<i class="fas fa-bell" aria-hidden="true"></i> ';
        a.appendChild(document.createTextNode('New order ' + (data.newest ? data.newest.text : '') + ' - view'));
        var x = document.createElement('button');
        x.type = 'button'; x.className = 'close'; x.setAttribute('aria-label', 'Close'); x.innerHTML = '&times;';
        x.onclick = function () { el.remove(); };
        el.appendChild(a); el.appendChild(x);
        document.body.appendChild(el);
    }

    function announce(data) {
        // only one tab rings for each order
        var key = data.last + ':' + data.to_handle;
        if (store('orderChimed') === key) return;
        store('orderChimed', key);
        toast(data);
        if (soundOn()) chime();
        if (soundOn() && document.hidden && window.Notification && Notification.permission === 'granted') {
            try {
                var n = new Notification('New order', { body: data.newest ? data.newest.text : '', tag: 'order-' + data.last,
                                                       icon: '/static/images/icon-192.png' });
                n.onclick = function () { window.focus(); location.href = data.orders_url; };
            } catch (e) { /* some phones only allow this from an installed app */ }
        }
    }

    function show(data) {
        if (badge) { badge.textContent = data.to_handle; badge.hidden = !data.to_handle; }
        if (returnsBadge) { returnsBadge.textContent = data.returns || 0; returnsBadge.hidden = !data.returns; }
        if (reviewsBadge) { reviewsBadge.textContent = data.reviews || 0; reviewsBadge.hidden = !data.reviews; }
        document.title = (data.to_handle ? '(' + data.to_handle + ') ' : '') + baseTitle;
        if (known && (data.last > known.last || data.to_handle > known.to_handle)) announce(data);
        known = { last: data.last, to_handle: data.to_handle };
    }

    function poll() {
        clearTimeout(timer);
        fetch(url, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
            .then(function (r) {
                if (!r.ok || (r.headers.get('Content-Type') || '').indexOf('json') < 0) throw new Error('logged out');
                return r.json();
            })
            .then(function (data) { show(data); timer = setTimeout(poll, 30000); })
            .catch(function () { timer = setTimeout(poll, 120000); });
    }

    btn.addEventListener('click', function () {
        var on = !soundOn();
        store('orderSound', on ? '1' : '0');
        showButton();
        if (on) {
            chime();      // a click lets the browser play sound later, and lets you hear what it sounds like
            if (window.Notification && Notification.permission === 'default') Notification.requestPermission();
        }
    });
    document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
    showButton();
    poll();
})();
