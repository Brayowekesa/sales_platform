// Services pages: the booking form (prices, area check, days and times, "Pick a date"), the move page,
// and the deposit waiting page (polls until the M-Pesa payment comes in).
(function () {
    function money(n) {
        n = Math.round(Number(n) || 0);
        return 'KSh ' + n.toLocaleString('en-US');
    }
    function $(id) { return document.getElementById(id); }

    // ---------------------------------------------------------- days and times (booking, move, return visit)
    var availEl = $('svc-avail');
    var avail = availEl ? JSON.parse(availEl.textContent) : null;

    function showSlots(day) {
        var box = $('slots');
        if (!box || !avail || !avail[day]) return;
        var checked = box.querySelector('input:checked');
        var keep = checked ? checked.value : null;
        box.innerHTML = '';
        avail[day].slots.forEach(function (s) {
            var label = document.createElement('label');
            label.className = 'svc-slot' + (s.left ? '' : ' is-full');
            var input = document.createElement('input');
            input.type = 'radio'; input.name = 'slot'; input.value = s.key; input.disabled = !s.left;
            if (s.left && s.key === keep) input.checked = true;
            var name = document.createElement('span'); name.textContent = s.label;
            var left = document.createElement('small'); left.textContent = s.left ? s.left + ' left' : 'Full';
            label.appendChild(input); label.appendChild(name); label.appendChild(left);
            box.appendChild(label);
        });
        if (!box.querySelector('input:checked')) {
            var first = box.querySelector('input:not(:disabled)');
            if (first) first.checked = true;
        }
        box.dispatchEvent(new Event('change', {bubbles: true}));
    }

    function pickDay(day) {
        var chips = $('day-chips');
        if (!chips || !avail || !avail[day]) return;
        var input = chips.querySelector('input[value="' + day + '"]');
        if (!input) {
            // a day from the calendar: it takes the place of the last day chip
            var labels = chips.querySelectorAll('label.svc-chip');
            var last = labels[labels.length - 1];
            input = last.querySelector('input');
            input.value = day;
            last.querySelector('span').innerHTML = '<small>' + avail[day].weekday + '</small>' + avail[day].day;
        }
        input.checked = true;
        showSlots(day);
    }

    var chipsBox = $('day-chips');
    if (chipsBox) {
        chipsBox.addEventListener('change', function (e) { if (e.target.name === 'day') showSlots(e.target.value); });
    }

    var cal = $('svc-cal');
    if (cal) {
        var opener = null;
        document.querySelectorAll('[data-cal-open]').forEach(function (b) {
            b.addEventListener('click', function () { opener = b; cal.hidden = false; var f = cal.querySelector('.is-free'); if (f) f.focus(); });
        });
        function close() { cal.hidden = true; if (opener) opener.focus(); }
        cal.addEventListener('click', function (e) {
            if (e.target === cal || e.target.hasAttribute('data-cal-close')) close();
            var day = e.target.getAttribute('data-day');
            if (day) { pickDay(day); close(); }
        });
        document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !cal.hidden) close(); });
    }

    // ---------------------------------------------------------- the booking form
    var form = $('svc-book');
    if (form) {
        var mpesa = form.dataset.mpesa === '1', repair = form.dataset.repair === '1', upfront = Number(form.dataset.upfront) || 0;
        var zone = $('zone'), submit = $('svc-submit'), word = submit.dataset.word;

        function picked(name) { return form.querySelector('input[name="' + name + '"]:checked') || form.querySelector('input[type=hidden][name="' + name + '"]'); }
        function travel() { var o = zone.options[zone.selectedIndex]; return o && o.value ? Number(o.dataset.fee) || 0 : 0; }
        function covered() { var o = zone.options[zone.selectedIndex]; return !o || !o.value || o.dataset.cover === '1'; }

        function update() {
            var fee = travel();
            if ($('sum-travel')) $('sum-travel').textContent = money(fee);
            var pay = picked('pay'), how = pay ? pay.value : 'none';
            if ($('mpesa-box')) $('mpesa-box').hidden = !(how === 'deposit' || how === 'all');
            if (!repair) {
                var opt = picked('option'), add = picked('addon');
                var price = opt ? Number(opt.dataset.price) || 0 : 0, extra = add ? Number(add.dataset.price) || 0 : 0;
                var total = price + extra + fee;
                if ($('sum-option-label') && opt && opt.value) $('sum-option-label').textContent = opt.value;
                $('sum-option').textContent = money(price);
                if ($('sum-addon-row')) { $('sum-addon-row').hidden = !extra; $('sum-addon').textContent = money(extra); }
                $('sum-total').textContent = money(total);
                var now = how === 'all' ? total : (how === 'none' ? 0 : Math.min(upfront, total));
                if ($('sum-now')) {
                    $('sum-now').textContent = money(now);
                    $('sum-now-label').textContent = how === 'all' || !upfront ? 'To pay now' : (how === 'wallet' ? 'Deposit from your wallet' : 'Deposit to pay now');
                    $('sum-later').textContent = money(total - now);
                }
                if (mpesa && (upfront > 0 || how === 'all')) {
                    submit.textContent = how === 'all' ? 'Pay ' + money(total) + ' and book'
                        : (how === 'wallet' ? 'Book and pay the deposit from my wallet' : 'Pay ' + money(now) + ' ' + word + ' and book');
                }
            } else if (mpesa && upfront > 0) {
                submit.textContent = how === 'wallet' ? 'Book and pay the call-out from my wallet' : 'Pay ' + money(upfront) + ' ' + word + ' and book';
            }
            // the area: covered or not
            var o = zone.options[zone.selectedIndex], ok = covered();
            $('zone-ok').hidden = !(o && o.value && ok);
            $('zone-no').hidden = ok;
            if (!ok) $('zone-no-name').textContent = o.dataset.name;
            $('zone-fee-text').textContent = fee ? 'Travel fee ' + money(fee) + '.' : 'No travel fee.';
            $('when-step').classList.toggle('is-off', !ok);
            $('when-off').hidden = ok;
            $('when-body').hidden = !ok;
            submit.disabled = !ok;
            if (!mpesa || (!upfront && how !== 'all')) submit.textContent = ok && picked('day') ? 'Request booking for ' + dayText() : 'Request booking';
        }
        function dayText() {
            var d = picked('day');
            return d && avail && avail[d.value] ? avail[d.value].label : '';
        }
        form.addEventListener('change', update);
        update();

        var saved = $('saved');
        if (saved) {
            saved.addEventListener('change', function () {
                var o = saved.options[saved.selectedIndex], d = o.dataset;
                function set(id, v) { var el = $(id); if (el) el.value = v || ''; }
                if (!o.value) { ['address', 'landmark', 'location'].forEach(function (id) { set(id, ''); }); return; }
                set('contact_name', d.name); set('contact_phone', d.phone); set('address', d.address); set('landmark', d.landmark);
                set('location', d.location); set('zone', d.zone);
                update();
            });
        }
        form.addEventListener('submit', function (e) {
            if (!picked('slot')) { e.preventDefault(); alertBox('Pick a time.'); return; }
            submit.disabled = true;
            setTimeout(function () { submit.disabled = false; }, 8000);
        });
        function alertBox(text) {
            var w = $('when-step');
            var p = w.querySelector('.svc-pick-error') || document.createElement('p');
            p.className = 'svc-pick-error text-danger font-weight-bold mt-2 mb-0'; p.textContent = text;
            w.appendChild(p); w.scrollIntoView({behavior: 'smooth', block: 'center'});
        }
    }

    // ---------------------------------------------------------- waiting for the deposit
    var wait = $('svc-wait');
    if (wait) {
        var url = wait.dataset.statusUrl, left = Number(wait.dataset.holdLeft) || 0, clock = $('svc-clock'), tries = 0;
        function tick() {
            if (!clock) return;
            left = Math.max(0, left - 1);
            clock.textContent = Math.floor(left / 60) + ':' + ('0' + (left % 60)).slice(-2);
        }
        setInterval(tick, 1000);
        function poll() {
            tries++;
            fetch(url, {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (!d.held || (d.failed && wait.dataset.failed !== '1')) { window.location.reload(); return; }
                    if (tries < 120) setTimeout(poll, tries < 20 ? 3000 : 6000);
                })
                .catch(function () { if (tries < 120) setTimeout(poll, 8000); });
        }
        setTimeout(poll, 3000);
    }
})();
