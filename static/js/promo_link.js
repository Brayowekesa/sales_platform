// Promotion form: pick what the banner links to from a list instead of typing the address.
// Without JavaScript the plain link box still works (the list stays hidden).
(function () {
    var box = document.querySelector('[data-link-picker]');
    if (!box) return;
    var pick = box.querySelector('.link-pick');
    var other = box.querySelector('.link-other');
    var input = other.querySelector('input');
    var label = other.querySelector('.link-other-label');
    pick.hidden = false;
    if (label) label.textContent = 'Link address';
    function show() {
        var isOther = pick.value === '__other';
        other.hidden = !isOther;
        if (!isOther) input.value = pick.value;          // the hidden box carries the chosen link
        else if (document.activeElement === pick) input.focus();
    }
    pick.addEventListener('change', show);
    show();
})();
