// Checkout page: what the customer typed is kept in this tab until the order is placed (a phone may close the page
// while they look for a landmark or an M-Pesa message, and a sold out item sends them back to the cart), the total
// they saw goes along with the order, and "Place order" without a network says so instead of losing the page.
(function () {
    var form = document.getElementById('checkout-form');
    if (!form) return;
    var KEY = 'esa-checkout';
    var TEXT = ['contact_name', 'contact_phone', 'recipient_name', 'recipient_phone', 'gift_message', 'shipping_address', 'landmark',
                'location', 'phone_number', 'save_label'];
    var token = form.elements.checkout_token ? form.elements.checkout_token.value : '';

    function read() {
        try { var d = JSON.parse(sessionStorage.getItem(KEY)); return d && d.token === token ? d : null; } catch (e) { return null; }
    }
    function radio(name) { var r = form.querySelector('input[name="' + name + '"]:checked'); return r ? r.value : ''; }
    function save() {
        var d = {token: token, text: {}, zone: radio('delivery_zone'), pay: radio('payment_method'), address: radio('saved_address_id'),
                 gift: !!(form.elements.is_gift && form.elements.is_gift.checked), wallet: ticked('use_wallet'), credit: ticked('use_credit'),
                 keep: ticked('save_address')};
        TEXT.forEach(function (n) { if (form.elements[n]) d.text[n] = form.elements[n].value; });
        try { sessionStorage.setItem(KEY, JSON.stringify(d)); } catch (e) { /* private window or full: nothing is kept */ }
    }
    function ticked(id) { var el = document.getElementById(id); return el ? el.checked : null; }
    function tick(id, on) {
        var el = document.getElementById(id);
        if (el && on !== null && el.checked !== on) { el.checked = on; el.dispatchEvent(new Event('change', {bubbles: true})); }
    }
    function choose(name, value, tell) {
        form.querySelectorAll('input[name="' + name + '"]').forEach(function (r) {
            if (r.value !== value || r.checked) return;
            r.checked = true;
            if (tell) r.dispatchEvent(new Event('change', {bubbles: true}));
        });
    }
    function restore(d) {
        tick('is_gift', d.gift);
        choose('saved_address_id', d.address);             // quietly: picking one would overwrite what they typed
        choose('delivery_zone', d.zone, true);
        choose('payment_method', d.pay, true);
        tick('use_wallet', d.wallet);
        tick('use_credit', d.credit);
        TEXT.forEach(function (n) { if (form.elements[n] && typeof d.text[n] === 'string') form.elements[n].value = d.text[n]; });
        tick('save_address', d.keep);
        var status = document.getElementById('location-status');
        if (status && d.text.location) status.textContent = 'Location added';
    }

    // A page that comes back with a message from the shop already has what they typed
    var draft = form.dataset.fresh === '1' ? read() : null;
    if (draft) restore(draft);
    form.addEventListener('input', save);
    form.addEventListener('change', save);
    form.addEventListener('click', function () { setTimeout(save, 0); });        // the Home / Office chips
    window.addEventListener('pagehide', save);

    form.addEventListener('submit', function (e) {
        save();
        var by = e.submitter;
        if (by && by.name) return;                         // a promo code or an installation, not the order
        var total = document.getElementById('summary-total');
        if (total && total.dataset.value) form.elements.seen_total.value = total.dataset.value;
        var off = document.getElementById('offline-note');
        off.hidden = navigator.onLine !== false;
        if (navigator.onLine === false) {
            e.preventDefault();
            e.stopPropagation();                           // the buttons stay ready to press again (main.js)
            off.focus();
            off.scrollIntoView({block: 'center'});
        }
    });
    window.addEventListener('online', function () { document.getElementById('offline-note').hidden = true; });
})();
