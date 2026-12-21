/* Admin product form: "Sizes & colours" rows (add, quick-add all combinations, drop new rows, live total). */
(function () {
    'use strict';
    var body = document.getElementById('variant-rows');
    var tpl = document.getElementById('variant-row-template');
    if (!body || !tpl) { return; }
    var wrap = document.querySelector('.variant-table-wrap');
    var totalEl = document.getElementById('variant-total');
    var stockInput = document.getElementById('stock');
    var stockNote = document.getElementById('stock-from-variants');

    function rows() { return Array.prototype.slice.call(body.querySelectorAll('.variant-row')); }
    function isRemoved(row) { var cb = row.querySelector('input[name="v_remove"]'); return cb && cb.checked; }
    function key(size, colour) { return [size, colour].filter(Boolean).join(' · ').toLowerCase(); }

    function refresh() {
        var live = rows().filter(function (r) { return !isRemoved(r); });
        var total = live.reduce(function (sum, r) { return sum + (parseInt(r.querySelector('.variant-stock').value, 10) || 0); }, 0);
        wrap.hidden = rows().length === 0;
        if (totalEl) { totalEl.textContent = total; }
        rows().forEach(function (r) { r.classList.toggle('is-removed', isRemoved(r)); });
        if (stockInput) {
            var hasRows = live.length > 0;
            stockInput.readOnly = hasRows;
            if (hasRows) { stockInput.value = total; }
            if (stockNote) { stockNote.hidden = !hasRows; }
        }
    }

    function addRow(size, colour) {
        var row = tpl.content.firstElementChild.cloneNode(true);
        row.querySelector('input[name="v_size"]').value = size || '';
        row.querySelector('input[name="v_colour"]').value = colour || '';
        body.appendChild(row);
        return row;
    }

    function split(text) {
        return text.split(',').map(function (s) { return s.trim().replace(/\s+/g, ' '); }).filter(Boolean);
    }

    document.getElementById('variant-add-row').addEventListener('click', function () {
        var row = addRow('', '');
        refresh();
        row.querySelector('input[name="v_size"]').focus();
    });

    document.getElementById('variant-quick-add').addEventListener('click', function () {
        var sizesEl = document.getElementById('quick_sizes'), coloursEl = document.getElementById('quick_colours');
        var sizes = split(sizesEl.value), colours = split(coloursEl.value);
        if (!sizes.length && !colours.length) { sizesEl.focus(); return; }
        var have = {};
        rows().forEach(function (r) {
            have[key(r.querySelector('input[name="v_size"]').value.trim(), r.querySelector('input[name="v_colour"]').value.trim())] = true;
        });
        var added = 0;
        (sizes.length ? sizes : ['']).forEach(function (s) {
            (colours.length ? colours : ['']).forEach(function (c) {
                if (!have[key(s, c)]) { addRow(s, c); have[key(s, c)] = true; added++; }
            });
        });
        sizesEl.value = ''; coloursEl.value = '';
        refresh();
        if (window.showToast) { window.showToast(added ? added + ' added - now fill in the stock of each.' : 'Those are already in the list.', added ? 'success' : 'info'); }
    });

    // Enter in the quick boxes adds the rows; it would otherwise save the whole product
    ['quick_sizes', 'quick_colours'].forEach(function (id) {
        document.getElementById(id).addEventListener('keydown', function (e) {
            if (e.key === 'Enter') { e.preventDefault(); document.getElementById('variant-quick-add').click(); }
        });
    });

    // Back to this form after saving: unlock it again (see form.js-once in main.js)
    window.addEventListener('pageshow', function () {
        var form = body.closest('form');
        if (form.dataset.sent !== '1') { return; }
        form.dataset.sent = '';
        form.querySelectorAll('button[type=submit], input[type=submit]').forEach(function (b) { b.disabled = false; });
    });

    body.addEventListener('click', function (e) {
        var btn = e.target.closest('.js-drop-row');
        if (btn) { btn.closest('.variant-row').remove(); refresh(); }
    });
    body.addEventListener('input', refresh);
    body.addEventListener('change', refresh);
    refresh();
})();
