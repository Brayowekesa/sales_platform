// "Use my current location" (checkout and saved addresses): stores the phone's position so the rider
// can open it in Google Maps. When it fails it says why, and the button becomes "Try again".
(function () {
    var btn = document.getElementById('use-location'), status = document.getElementById('location-status'),
        field = document.getElementById('location');
    if (!btn || !status || !field) return;
    var setLabel = btn.dataset.setLabel || 'Update location';
    var icon = function (name) { return '<i class="fas ' + name + ' mr-1" aria-hidden="true"></i>'; };

    function say(html, kind) {
        status.innerHTML = html;
        status.className = 'small location-status' + (kind ? ' is-' + kind : ' text-muted');
    }
    function retry() { btn.disabled = false; btn.innerHTML = icon('fa-redo-alt') + 'Try again'; }

    if (!navigator.geolocation) { btn.style.display = 'none'; return; }
    if (!window.isSecureContext) {
        // phones only share location with https:// sites (the live shop is https)
        btn.disabled = true;
        say("Location only works on the secure (https://) shop. The address and landmark are enough.", 'warn');
        return;
    }

    var REASONS = {
        1: "Location is blocked for this site. Tap the lock or ⓘ next to the web address, allow Location, then tap Try again.",
        2: "Your phone couldn't find where you are. Turn on Location (GPS) in your phone's quick settings, then tap Try again.",
        3: "Finding your location took too long. Move near a window or outside, then tap Try again."
    };

    function done(pos) {
        field.value = pos.coords.latitude.toFixed(6) + ',' + pos.coords.longitude.toFixed(6);
        var acc = Math.round(pos.coords.accuracy);
        var map = 'https://www.google.com/maps?q=' + field.value;
        say('<i class="fas fa-check-circle text-success" aria-hidden="true"></i> Location added'
            + (acc >= 5 ? ' (accurate to about ' + acc.toLocaleString() + ' m)' : '')
            + ' · <a href="' + map + '" target="_blank" rel="noopener">Check it on the map</a>', 'ok');
        btn.disabled = false;
        btn.classList.add('is-set');
        btn.innerHTML = icon('fa-redo-alt') + setLabel;
        btn.blur();
    }

    function failed(err) {
        say((REASONS[err && err.code] || "Couldn't get your location.") + ' The address and landmark are enough.', 'warn');
        retry();
    }

    btn.addEventListener('click', function () {
        btn.disabled = true;
        btn.innerHTML = icon('fa-spinner fa-spin') + 'Finding you...';
        say('Finding your location... allow it if your phone asks.');
        // try GPS first; if that is slow or unavailable, accept the network's rougher position
        navigator.geolocation.getCurrentPosition(done, function (err) {
            if (err && err.code === 1) { failed(err); return; }
            navigator.geolocation.getCurrentPosition(done, failed, {enableHighAccuracy: false, timeout: 20000, maximumAge: 120000});
        }, {enableHighAccuracy: true, timeout: 12000, maximumAge: 0});
    });
})();
