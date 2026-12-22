// Suggestions under every search box while the customer types. Without this file (or when the network is slow) the
// boxes work as always: Enter or the magnifier opens the results page.
(function () {
    var WAIT = 200, SHORTEST = 2, KEEP = 40;      // ms after the last key; letters needed; answers remembered
    var answers = {}, order = [];

    function clean(text) { return text.replace(/\s+/g, ' ').trim().toLowerCase().slice(0, 100); }

    function ask(words, done) {
        if (answers[words]) { done(answers[words]); return; }
        fetch('/search/suggest?query=' + encodeURIComponent(words), {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
            .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
            .then(function (a) {
                answers[words] = a;
                order.push(words);
                if (order.length > KEEP) delete answers[order.shift()];
                done(a);
            }).catch(function () { done(null); });      // no suggestions is not an error worth showing
    }

    function attach(input, n) {
        var form = input.form, id = 'suggest-' + n, timer = null, latest = '', current = -1;
        if (!form) return;
        var list = document.createElement('div'), say = document.createElement('span');
        list.id = id;
        list.className = 'suggest-list';
        list.hidden = true;
        list.setAttribute('role', 'listbox');
        list.setAttribute('aria-label', 'Suggestions');
        say.className = 'sr-only';
        say.setAttribute('role', 'status');
        form.classList.add('has-suggest');
        form.appendChild(list);
        form.appendChild(say);
        var set = {role: 'combobox', autocomplete: 'off', 'aria-autocomplete': 'list', 'aria-expanded': 'false', 'aria-controls': id};
        Object.keys(set).forEach(function (k) { input.setAttribute(k, set[k]); });

        function rows() { return list.querySelectorAll('[role=option]'); }

        function pick(i) {
            var all = rows();
            current = i;
            all.forEach(function (row, at) {
                row.setAttribute('aria-selected', at === i ? 'true' : 'false');
                row.classList.toggle('is-picked', at === i);
            });
            if (i >= 0) {
                input.setAttribute('aria-activedescendant', all[i].id);
                all[i].scrollIntoView({block: 'nearest'});
            } else { input.removeAttribute('aria-activedescendant'); }
        }

        function close() {
            clearTimeout(timer);
            latest = '';
            list.hidden = true;
            input.setAttribute('aria-expanded', 'false');
            pick(-1);
        }

        function fit() {        // never behind the phone's keyboard
            var view = window.visualViewport, bottom = view ? view.offsetTop + view.height : window.innerHeight;
            list.style.maxHeight = Math.max(150, bottom - list.getBoundingClientRect().top - 8) + 'px';
        }

        function show(answer) {
            if (!answer || !answer.count) { var words = latest; close(); latest = words; say.textContent = ''; return; }
            list.innerHTML = answer.html;
            rows().forEach(function (row, at) { row.id = id + '-' + at; });
            list.hidden = false;
            list.scrollTop = 0;
            input.setAttribute('aria-expanded', 'true');
            pick(-1);
            fit();
            say.textContent = answer.count + (answer.count === 1 ? ' suggestion' : ' suggestions');
        }

        function look(wait) {
            var words = clean(input.value);
            clearTimeout(timer);
            if (words.length < SHORTEST) { close(); return; }
            if (words === latest && !list.hidden) return;
            latest = words;
            timer = setTimeout(function () {
                ask(words, function (answer) {      // an answer to older letters, or after leaving the box, is dropped
                    if (words === latest && document.activeElement === input) show(answer);
                });
            }, wait);
        }

        input.addEventListener('input', function () { look(WAIT); });
        input.addEventListener('blur', close);
        list.addEventListener('mousedown', function (e) { e.preventDefault(); });      // keep the box active while a row is tapped
        form.addEventListener('submit', close);
        window.addEventListener('pageshow', function (e) { if (e.persisted) close(); });
        if (window.visualViewport) window.visualViewport.addEventListener('resize', function () { if (!list.hidden) fit(); });
        input.addEventListener('keydown', function (e) {
            if (e.isComposing) return;
            var count = rows().length;
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                if (list.hidden) { if (e.key === 'ArrowDown') look(0); return; }
                e.preventDefault();
                var next = current + (e.key === 'ArrowDown' ? 1 : -1);
                pick(next >= count ? -1 : next < -1 ? count - 1 : next);      // past either end: back in the box
            } else if (e.key === 'Enter' && !list.hidden && current >= 0) {
                e.preventDefault();
                rows()[current].click();
            } else if (e.key === 'Escape' && !list.hidden) {
                e.preventDefault();      // the first Escape closes the list, the next one empties the box
                close();
            }
        });
    }

    document.querySelectorAll('input[type=search][name=query]').forEach(attach);
})();
