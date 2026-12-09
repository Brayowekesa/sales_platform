/* Size / colour picker (templates/includes/_variant_picker.html).
   Keeps the hidden variant_id in step with the chosen chips, crosses out combinations that are sold out,
   shows "Only 2 left in M", limits the quantity, and stops "Add to cart" until a choice is made
   (the server checks this too). */
(function () {
    'use strict';
    document.querySelectorAll('.variant-picker').forEach(function (picker) {
        var variants;
        try { variants = JSON.parse(picker.getAttribute('data-variants')) || []; } catch (e) { return; }
        var form = picker.closest('form');
        if (!form || !variants.length) { return; }
        var hidden = picker.querySelector('input[name="variant_id"]');
        var hint = picker.querySelector('.variant-hint');
        var prompt = hint.getAttribute('data-prompt');
        var hasSize = !!picker.querySelector('[data-option="size"]');
        var hasColour = !!picker.querySelector('[data-option="colour"]');
        var qty = form.querySelector('input[name="quantity"]');
        var qtyMax = qty ? parseInt(qty.getAttribute('max'), 10) || null : null;

        // words come from the page, so they follow the language chosen (English / Kiswahili)
        function say(key, english, values) {
            var text = picker.getAttribute('data-t-' + key) || english;
            Object.keys(values || {}).forEach(function (k) { text = text.split('{' + k + '}').join(values[k]); });
            return text;
        }
        function chosen(name) {
            var el = picker.querySelector('input[name="' + name + '"]:checked');
            return el ? el.value : null;
        }
        function find(size, colour) {
            for (var i = 0; i < variants.length; i++) {
                var v = variants[i];
                if ((!hasSize || v.size === size) && (!hasColour || v.colour === colour)) { return v; }
            }
            return null;
        }
        function stockOf(name, value, otherValue) {
            var other = name === 'size' ? 'colour' : 'size';
            return variants.reduce(function (sum, v) {
                return sum + (v[name] === value && (otherValue === null || v[other] === otherValue) ? v.stock : 0);
            }, 0);
        }
        function current() {
            var s = chosen('size'), c = chosen('colour');
            if ((hasSize && !s) || (hasColour && !c)) { return null; }
            return find(s, c);
        }
        function setText(selector, text) {
            document.querySelectorAll(selector).forEach(function (el) { el.textContent = text; });
        }

        function update() {
            var s = chosen('size'), c = chosen('colour');
            picker.querySelectorAll('.variant-input').forEach(function (input) {
                var other = input.name === 'size' ? c : s;
                var total = stockOf(input.name, input.value, null);
                var here = (hasSize && hasColour) ? stockOf(input.name, input.value, other) : total;
                input.disabled = total <= 0;
                var label = picker.querySelector('label[for="' + input.id + '"]');
                if (label) { label.classList.toggle('is-soldout', here <= 0); }
            });
            picker.querySelectorAll('[data-chosen]').forEach(function (el) {
                el.textContent = chosen(el.getAttribute('data-chosen')) || say('choose', 'choose one');
                el.classList.toggle('is-set', !!chosen(el.getAttribute('data-chosen')));
            });
            var v = current();
            hidden.value = v && v.stock > 0 ? v.id : '';
            hint.className = 'variant-hint';
            if (!v) {
                hint.textContent = picker.classList.contains('needs-choice') ? prompt : '';
                if (picker.classList.contains('needs-choice')) { hint.classList.add('is-error'); }
            } else if (v.stock <= 0) {
                hint.textContent = say('soldout', '{label} is sold out - please choose another.', {label: v.label});
                hint.classList.add('is-error');
            } else if (v.stock <= 5) {
                hint.textContent = say('left', 'Only {n} left in {label}', {n: v.stock, label: v.label});
                hint.classList.add('is-low');
            } else {
                hint.textContent = say('instock', '{label} is in stock', {label: v.label});
                hint.classList.add('is-ok');
            }
            if (v && v.stock > 0) { picker.classList.remove('needs-choice'); }
            if (qty) {
                var max = v && v.stock > 0 ? v.stock : qtyMax;
                if (max) {
                    qty.setAttribute('max', max);
                    if (parseInt(qty.value, 10) > max) { qty.value = max; }
                }
                if (qty.tagName === 'SELECT' && v && v.stock > 0) {
                    Array.prototype.forEach.call(qty.options, function (o) { o.disabled = parseInt(o.value, 10) > v.stock; });
                    if (qty.selectedOptions[0] && qty.selectedOptions[0].disabled) { qty.value = String(Math.min(v.stock, qty.options.length)); }
                }
            }
            // The phone buy bar shows the choice too
            setText('[data-variant-label]', v && v.stock > 0 ? v.label : '');
            document.querySelectorAll('[data-variant-action]').forEach(function (el) {
                el.textContent = el.getAttribute(v && v.stock > 0 ? 'data-ready' : 'data-choose');
            });
        }

        picker.addEventListener('change', function (e) {
            var t = e.target;
            if (!t.classList || !t.classList.contains('variant-input')) { return; }
            if (hasSize && hasColour) {
                // Picking a size that isn't left in the chosen colour (or the other way round): clear the other choice
                var otherName = t.name === 'size' ? 'colour' : 'size';
                var otherValue = chosen(otherName);
                if (otherValue !== null && stockOf(t.name, t.value, otherValue) <= 0) {
                    picker.querySelector('input[name="' + otherName + '"]:checked').checked = false;
                }
            }
            update();
        });

        // No choice yet: don't add to cart (stop the AJAX handler in main.js too), point at the chips
        form.addEventListener('submit', function (e) {
            if (hidden.value) { return; }
            e.preventDefault();
            e.stopImmediatePropagation();
            picker.classList.add('needs-choice');
            update();
            var first = picker.querySelector('.variant-group input:not(:disabled):not(:checked)');
            var groups = picker.querySelectorAll('.variant-group');
            for (var i = 0; i < groups.length; i++) {
                if (!groups[i].querySelector('input:checked')) {
                    first = groups[i].querySelector('input:not(:disabled)') || first;
                    break;
                }
            }
            picker.scrollIntoView({ behavior: 'smooth', block: 'center' });
            if (first) { setTimeout(function () { first.focus({ preventScroll: true }); }, 250); }
        });

        // Only one choice in a group (e.g. one colour): choose it already
        picker.querySelectorAll('.variant-group').forEach(function (group) {
            var open = group.querySelectorAll('input:not(:disabled)');
            if (open.length === 1) { open[0].checked = true; }
        });
        update();
    });
})();
