$(document).ready(function() {

    // 0. CSRF Token Setup for AJAX (Optional, usually handled by form.serialize())
    // var csrfToken = $('meta[name="csrf-token"]').attr('content'); 
    // $.ajaxSetup({
    //     beforeSend: function(xhr, settings) {
    //         if (!/^(GET|HEAD|OPTIONS|TRACE)$/i.test(settings.type) && !this.crossDomain) {
    //             xhr.setRequestHeader("X-CSRFToken", csrfToken);
    //         }
    //     }
    // });

    // Toast helper (replaces alert() popups). Usage: showToast('Saved', 'success'|'danger'|'info')
    window.showToast = function(message, type) {
        var icons = {success: 'fa-check-circle', danger: 'fa-exclamation-circle', info: 'fa-info-circle'};
        type = icons[type] ? type : 'info';
        var $stack = $('#toast-stack');
        if (!$stack.length) { $stack = $('<div id="toast-stack" aria-live="polite"></div>').appendTo('body'); }
        var $t = $('<div class="toast-msg toast-' + type + '" role="status"></div>')
            .append($('<i class="fas ' + icons[type] + '"></i>'))
            .append($('<span></span>').text(message));
        $stack.append($t);
        setTimeout(function() { $t.addClass('show'); }, 10);
        setTimeout(function() { $t.removeClass('show'); setTimeout(function() { $t.remove(); }, 300); }, 3200);
    };

    // Escape closes the phone menu and goes back to its button (keyboards and screen readers)
    $(document).on('keydown', function (e) {
        var $open = $('.navbar-collapse.show');
        if (e.key !== 'Escape' || !$open.length || $('.dropdown-menu.show, .modal.show').length) return;
        $open.collapse('hide');
        $('.navbar-toggler[data-target="#' + $open.attr('id') + '"]').trigger('focus');
    });

    // 1. AJAX Add to Cart (targets forms with class 'add-to-cart-form-js')
    $('body').on('submit', '.add-to-cart-form-js', function(e) {
        e.preventDefault();
        var form = $(this);
        var btn = form.find('button[type=submit]').prop('disabled', true);
        $.ajax({
            type: "POST",
            url: form.attr('action'),
            data: form.serialize(),
            success: function(response) {
                if (response && response.success) {
                    $('.js-cart-count').text(response.count).prop('hidden', !response.count);
                    showToast(response.message || 'Added to cart', 'success');
                    cartRefresh();                                               // added from the cart page's suggestions
                } else if (typeof response === 'string') {
                    // Not logged in: the server redirected us to the login page
                    showToast('Please log in to continue.', 'info');
                    setTimeout(function() { window.location = '/login'; }, 1200);
                } else {
                    showToast((response && response.message) || 'Could not process item.', 'danger');
                }
            },
            error: function(xhr) {
                if (xhr.status === 401) {
                    // Guest: go to login and come back to this page afterwards
                    showToast('Please log in to add items to your cart.', 'info');
                    setTimeout(function() { window.location = '/login?next=' + encodeURIComponent(window.location.pathname + window.location.search); }, 1000);
                    return;
                }
                var msg = (xhr.responseJSON && xhr.responseJSON.message) ||
                          (xhr.status === 400 ? 'Session expired - please refresh the page.' : 'Something went wrong. Please try again.');
                showToast(msg, 'danger');
            },
            complete: function() { btn.prop('disabled', false); }
        });
    });

    // 2. M-Pesa Details Toggle on Checkout Page
    if ($('input[name="payment_method"]').length && $('#mpesa-details').length) {
        const paymentMethodRadios = document.querySelectorAll('input[name="payment_method"]');
        const mpesaDetailsDiv = document.getElementById('mpesa-details');
        const mpesaPhoneNumberInput = document.querySelector('input[name="phone_number"]');
        function toggleMpesaDetails() {
            const selectedPaymentMethod = document.querySelector('input[name="payment_method"]:checked');
            if (selectedPaymentMethod && selectedPaymentMethod.value === 'Lipa na M-Pesa') {
                $(mpesaDetailsDiv).slideDown(); // Use jQuery slideDown for smoother effect
                // optional: empty means "use the contact phone"
            } else {
                $(mpesaDetailsDiv).slideUp(); // Use jQuery slideUp
                if (mpesaPhoneNumberInput) mpesaPhoneNumberInput.required = false;
            }
        }
        paymentMethodRadios.forEach(function (radio) { radio.addEventListener('change', toggleMpesaDetails); });
        toggleMpesaDetails(); // Initial check
    }

    // 3. Admin Sidebar Toggle with Hover-to-Show (for admin_layout.html)
    var $adminSidebar = $('#admin-sidebar');
    var $sidebarCollapseButton = $('#sidebarCollapse');
    var $sidebarHoverZone = $('#sidebar-hover-zone');

    if ($sidebarCollapseButton.length && $adminSidebar.length && $sidebarHoverZone.length) {
        
        // Function to show sidebar
        function showSidebar() {
            $adminSidebar.removeClass('hidden-by-click').addClass('hover-active');
        }

        // Function to hide sidebar (if it was shown by hover)
        function hideSidebarFromHover() {
            if ($adminSidebar.hasClass('hover-active') && !$adminSidebar.data('pinned-open')) {
                 $adminSidebar.removeClass('hover-active').addClass('hidden-by-click');
            }
        }
        
        // Initial state: if sidebar doesn't have 'hidden-by-click', it's pinned open
        if (!$adminSidebar.hasClass('hidden-by-click')) {
            $adminSidebar.data('pinned-open', true);
        }

        var $backdrop = $('#admin-backdrop');
        function isSmallScreen() { return window.matchMedia('(max-width: 991px)').matches; }
        function closeMobileSidebar() { $adminSidebar.removeClass('mobile-open'); $backdrop.removeClass('show'); }
        $backdrop.on('click', closeMobileSidebar);
        $('#sidebarClose').on('click', closeMobileSidebar);
        $(window).on('resize', function () { if (!isSmallScreen()) closeMobileSidebar(); });

        $sidebarCollapseButton.on('click', function () {
            if (isSmallScreen()) {
                // On phones the sidebar is a drawer: just open/close it
                var open = !$adminSidebar.hasClass('mobile-open');
                $adminSidebar.toggleClass('mobile-open', open);
                $backdrop.toggleClass('show', open);
                return;
            }
            // Laptops: collapse the menu to an icon rail (remembered for next time)
            var rail = !document.body.classList.contains('admin-rail');
            document.body.classList.toggle('admin-rail', rail);
            try { localStorage.setItem('adminRail', rail ? '1' : '0'); } catch (e) {}
        });

        $sidebarHoverZone.on('mouseenter', function () {
            if ($adminSidebar.hasClass('hidden-by-click')) { // Only show on hover if it was explicitly hidden
                showSidebar();
            }
        });

        $adminSidebar.on('mouseleave', function () {
             // If sidebar is not pinned open (i.e., it was hidden by click and then shown by hover)
            if (!$adminSidebar.data('pinned-open')) {
                hideSidebarFromHover();
            }
        });
    }

    // 4. Auto-dismiss flash messages (Bootstrap 4)
    window.setTimeout(function() {
        $(".alert-dismissible.fade.show").each(function() {
            $(this).alert('close');
        });
    }, 7000); // Dismiss after 7 seconds

    // Initialize Bootstrap components like dropdowns, carousels if not auto-init by data attributes
    $('.carousel').carousel();

    // 5. Promo strip: show 3 offers (2 on tablets, 1 on phones) and slide one step every few seconds
    (function () {
        var strip = document.querySelector('.promo-strip');
        if (!strip) return;
        var track = strip.querySelector('.promo-track');
        var tiles = Array.prototype.slice.call(track.children);
        var count = tiles.length;
        var dotsBox = strip.querySelector('.promo-dots');
        var reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        var INTERVAL = 4500, index = 0, perView = 3, timer = null, clones = [], paused = false;

        function viewsFor(width) { return width >= 900 ? 3 : (width >= 560 ? 2 : 1); }
        function stepSize() {
            var gap = parseFloat(getComputedStyle(track).columnGap) || 16;
            return tiles[0].getBoundingClientRect().width + gap;
        }
        function moveTo(i, animate) {
            track.style.transition = animate ? 'transform .6s cubic-bezier(.4,0,.2,1)' : 'none';
            track.style.transform = 'translateX(' + (-i * stepSize()) + 'px)';
            index = i;
            updateDots();
        }
        function next() {
            if (index >= count) { moveTo(0, false); void track.offsetWidth; }   // jump from the copied tiles back to the real start
            moveTo(index + 1, true);
        }
        function prev() {
            if (index <= 0) { moveTo(count, false); void track.offsetWidth; }
            moveTo(index - 1, true);
        }
        track.addEventListener('transitionend', function (e) {
            if (e.target !== track) return;          // ignore hover animations inside the tiles
            if (index >= count) moveTo(0, false);   // seamless loop
        });
        function updateDots() {
            if (!dotsBox) return;
            var active = index % count;
            Array.prototype.forEach.call(dotsBox.children, function (d, i) {
                d.classList.toggle('is-active', i === active);
                d.setAttribute('aria-selected', i === active ? 'true' : 'false');
            });
        }
        function buildDots() {
            if (!dotsBox) return;
            dotsBox.innerHTML = '';
            tiles.forEach(function (_, i) {
                var d = document.createElement('button');
                d.type = 'button'; d.className = 'promo-dot'; d.setAttribute('role', 'tab');
                d.setAttribute('aria-label', 'Show offer ' + (i + 1));
                d.addEventListener('click', function () { moveTo(i, true); restart(); });
                dotsBox.appendChild(d);
            });
        }
        function stop() { if (timer) { clearInterval(timer); timer = null; } }
        function start() {
            stop();
            if (reduceMotion || paused || strip.classList.contains('is-static')) return;
            timer = setInterval(next, INTERVAL);
        }
        function restart() { start(); }
        function setup() {
            clones.forEach(function (c) { c.remove(); }); clones = [];
            perView = Math.min(viewsFor(strip.clientWidth), count);
            strip.style.setProperty('--per-view', perView);
            var moving = count > perView;
            strip.classList.toggle('is-static', !moving);
            if (moving) {
                // copy the first tiles to the end so the strip can keep sliding in one direction
                for (var i = 0; i < perView; i++) {
                    var c = tiles[i].cloneNode(true);
                    c.setAttribute('aria-hidden', 'true'); c.setAttribute('tabindex', '-1');
                    track.appendChild(c); clones.push(c);
                }
            }
            moveTo(moving ? Math.min(index, count - 1) : 0, false);
            start();
        }

        var prevBtn = strip.querySelector('.promo-prev'), nextBtn = strip.querySelector('.promo-next');
        if (prevBtn) prevBtn.addEventListener('click', function () { prev(); restart(); });
        if (nextBtn) nextBtn.addEventListener('click', function () { next(); restart(); });
        strip.addEventListener('mouseenter', function () { paused = true; stop(); });
        strip.addEventListener('mouseleave', function () { paused = false; start(); });
        strip.addEventListener('focusin', function () { paused = true; stop(); });
        strip.addEventListener('focusout', function () { paused = false; start(); });
        document.addEventListener('visibilitychange', function () { document.hidden ? stop() : start(); });

        // swipe on phones
        var touchX = null;
        strip.addEventListener('touchstart', function (e) { touchX = e.touches[0].clientX; stop(); }, { passive: true });
        strip.addEventListener('touchend', function (e) {
            if (touchX === null) return;
            var dx = e.changedTouches[0].clientX - touchX; touchX = null;
            if (Math.abs(dx) > 40 && !strip.classList.contains('is-static')) { dx < 0 ? next() : prev(); }
            start();
        });

        var resizeTimer;
        window.addEventListener('resize', function () { clearTimeout(resizeTimer); resizeTimer = setTimeout(setup, 150); });
        buildDots();
        setup();
    })();

    // 5b. Styled file inputs: show the chosen file names
    $('body').on('change', '.js-file-names', function () {
        var names = Array.prototype.map.call(this.files || [], function (f) { return f.name; });
        var out = $(this).closest('.file-drop').find('.file-drop-names');
        out.text(names.length ? (names.length > 2 ? names.length + ' files chosen' : names.join(', ')) : '');
    });

    // 6. Selects that apply straight away (sort order, report filters): no extra button needed
    $('body').on('change', '.js-autosubmit', function () { if (this.form) this.form.submit(); });

    // 7. Arrow buttons for horizontal product strips
    $('body').on('click', '.scroll-btn', function () {
        var section = $(this).closest('section')[0];
        var strip = (section && section.querySelector('.horizontal-scroll-wrapper')) || document.getElementById('featured-strip');
        if (strip) strip.scrollBy({ left: (parseInt(this.dataset.scroll, 10) || 1) * strip.clientWidth * 0.8, behavior: 'smooth' });
    });

    // 8. Show / hide password
    $('body').on('click', '.js-show-password', function () {
        var input = document.getElementById(this.dataset.target);
        if (!input) return;
        var show = input.type === 'password';
        input.type = show ? 'text' : 'password';
        this.setAttribute('aria-pressed', show ? 'true' : 'false');
        this.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
        $(this).find('i').toggleClass('fa-eye', !show).toggleClass('fa-eye-slash', show);
    });

    // 9. Cart: every change is saved in the background and the cart is redrawn in place, so the page doesn't
    // jump to the top on each tap. One request at a time (a visitor's cart is in their cookie). Browsers
    // without fetch send the forms the normal way.
    var cartLive = window.fetch && window.FormData && window.DOMParser && document.getElementById('cart-live');
    var cartQueue = Promise.resolve(), cartWaiting = 0, cartTimer = null, cartTimerForm = null, cartFailed = false;

    function cartBusy() { return cartWaiting > 0 || cartTimer !== null; }

    function cartSteps(input) {                                                  // - and + are off at 1 and at the most we have
        var v = parseInt(input.value, 10), max = parseInt(input.max, 10) || 9999;
        $(input.form).find('.qty-step').each(function () { this.disabled = this.dataset.step === '1' ? v >= max : v <= 1; });
    }

    function showCart(html) {
        var doc = new DOMParser().parseFromString(html, 'text/html'), fresh = doc.getElementById('cart-live');
        if (!fresh) { window.location.reload(); return; }
        doc.querySelectorAll('.flash-area .alert').forEach(function (a) {
            var close = a.querySelector('.close');
            if (close) close.remove();
            var text = a.textContent.trim();
            if (text !== 'Cart updated.' && text !== 'Item added to cart!') {
                showToast(text, a.classList.contains('alert-success') ? 'success' : a.classList.contains('alert-danger') ? 'danger' : 'info');
            }
        });
        var count = doc.querySelector('.js-cart-count'), n = count ? parseInt(count.textContent, 10) || 0 : 0;
        $('.js-cart-count').text(n).prop('hidden', !n);
        if (cartBusy()) return;                                                  // a newer change is on its way
        cartLive.classList.remove('is-saving');
        var active = document.activeElement, id = cartLive.contains(active) ? active.id : '';
        if (id && active.matches('input[type=number]') && active.value !== active.defaultValue) return;   // still typing
        cartLive.innerHTML = fresh.innerHTML;
        watchBuyBars();
        if (!cartLive.querySelector('.cart-item')) window.scrollTo(0, 0);         // emptied: show that, not the footer
        var undo = document.getElementById('cart-undo'), total = cartLive.querySelector('.summary-total dd');
        var back = undo || (id && document.getElementById(id));
        if (back && back.disabled) back = document.getElementById(id.replace(/^(less|more)_/, function (m) { return m === 'less_' ? 'more_' : 'less_'; }));
        if (back && !back.disabled) back.focus({preventScroll: true});
        document.getElementById('cart-say').textContent = (undo ? undo.form.querySelector('span').textContent + ' ' : '') +
            (total ? 'Cart updated. Total ' + total.textContent + '.' : 'Your cart is empty.');
    }

    function cartRefresh() {
        if (!cartLive) return;
        fetch('/cart', {credentials: 'same-origin'}).then(function (r) { return r.text(); }).then(showCart).catch(function () {});
    }

    function cartSend(form) {
        var url = form.action, body = new FormData(form);
        cartWaiting++;
        cartFailed = false;
        cartLive.classList.add('is-saving');
        cartQueue = cartQueue.then(function () {
            return fetch(url, {method: 'POST', body: body, credentials: 'same-origin'});
        }).then(function (r) {
            if (!r.ok) { window.location.reload(); throw new Error('refused'); }     // e.g. the page was open for too long
            return r.text();
        }).then(function (html) { cartWaiting--; showCart(html); }).catch(function () {
            cartWaiting--;
            cartFailed = true;
            cartLive.classList.remove('is-saving');
            cartLive.querySelectorAll('.cart-qty input[name=quantity]').forEach(function (i) {
                i.value = i.defaultValue;
                cartSteps(i);
            });
            cartLive.querySelectorAll('button[data-sent]').forEach(function (b) { b.disabled = false; });
            showToast('That was not saved. Check your internet and try again.', 'danger');
        });
    }

    function cartFlush() {                                                       // send the change that is still waiting
        if (cartTimer === null) return;
        clearTimeout(cartTimer);
        cartTimer = null;
        cartSend(cartTimerForm);
    }

    function cartQuantity(input, wait) {
        if (!cartLive) { if (input.value !== input.defaultValue) input.form.submit(); return; }
        if (cartTimer !== null && cartTimerForm !== input.form) cartFlush();
        clearTimeout(cartTimer);
        cartTimerForm = input.form;
        cartTimer = setTimeout(cartFlush, wait);                                 // several quick taps are one change
    }

    // A typed quantity saves by itself when the box is left (the Update button is for browsers without JavaScript)
    $('body').on('change', '.cart-qty input[name=quantity]', function () {
        var max = parseInt(this.max, 10) || 9999, v = parseInt(this.value, 10);
        if (!(v >= 1)) { this.value = this.defaultValue; return; }
        if (v > max) { v = max; showToast('You can have at most ' + max + ' of this item.', 'info'); }
        this.value = v;
        if (this.value !== this.defaultValue || cartBusy()) cartQuantity(this, 0);
    });

    if (cartLive) {
        $(cartLive).on('submit', 'form', function (e) {
            if (e.isDefaultPrevented()) return;
            e.preventDefault();
            if (this.classList.contains('cart-qty')) { $(this).find('input[name=quantity]').trigger('blur').trigger('change'); return; }
            cartFlush();
            cartSend(this);
            $(this).find('button').prop('disabled', true).attr('data-sent', '1');
        });
        $(cartLive).on('click', '#cart-checkout, .buy-bar-btn', function (e) {
            if (!cartBusy()) return;                                             // wait for the last change to be saved
            e.preventDefault();
            cartFlush();
            cartQueue.then(function () {
                var link = document.getElementById('cart-checkout');
                if (!cartFailed && link) window.location = link.href;
            });
        });
    }
    // Back button: phones show the old page as it was, so the cart and its number may be out of date
    window.addEventListener('pageshow', function (e) {
        if (!e.persisted) return;
        if (document.getElementById('cart-live')) { window.location.reload(); return; }
        $.getJSON('/cart/count', function (r) { $('.js-cart-count').text(r.count).prop('hidden', !r.count); });
    });

    // Sticky buy/checkout bar on phones: only shown while the page's own button is off screen,
    // so it never sits on top of the button it repeats (or the text just above it)
    function watchBuyBars() {
        if (!('IntersectionObserver' in window)) return;
        document.querySelectorAll('.buy-bar[data-watch]').forEach(function (bar) {
            var target = document.querySelector(bar.dataset.watch);
            if (!target) return;
            new IntersectionObserver(function (entries) {
                var visible = entries[entries.length - 1].isIntersecting;
                bar.classList.toggle('is-away', visible);
                bar.setAttribute('aria-hidden', visible ? 'true' : 'false');
                bar.querySelectorAll('a,button').forEach(function (el) { el.tabIndex = visible ? -1 : 0; });
            }).observe(target);
        });
    }
    watchBuyBars();

    $('body').on('click', '.qty-step', function () {
        var input = document.getElementById(this.dataset.target);
        if (!input) return;
        var v = (parseInt(input.value, 10) || 1) + parseInt(this.dataset.step, 10);
        var max = parseInt(input.max, 10) || 9999;
        v = Math.max(1, Math.min(max, v));
        if (String(v) === input.value) return;
        input.value = v;
        cartSteps(input);
        cartQuantity(input, 350);
    });

    // 10. Checkout: one tap places the order. Both "Place order" buttons are locked while it is sent,
    //     so a second tap on a slow network doesn't send the form again ("Apply" a promo code is not locked).
    $('body').on('submit', '#checkout-form', function (e) {
        var by = e.originalEvent && e.originalEvent.submitter;
        if (by && by.name && by.name !== 'submit') return;          // apply_promo / remove_promo
        var form = this;
        if (form.dataset.placing === '1') { e.preventDefault(); return; }
        form.dataset.placing = '1';
        $(form).find('.js-place-order').prop('disabled', true).attr('aria-busy', 'true').each(function () {
            this.dataset.label = this.innerHTML;
            $(this).html('<i class="fas fa-spinner fa-spin mr-1" aria-hidden="true"></i> Placing your order…');
        });
    });
    // Coming back with the browser's Back button shows the page as it was: unlock the buttons again
    window.addEventListener('pageshow', function () {
        var form = document.getElementById('checkout-form');
        if (!form || form.dataset.placing !== '1') return;
        form.dataset.placing = '';
        $(form).find('.js-place-order').prop('disabled', false).removeAttr('aria-busy').each(function () {
            if (this.dataset.label) this.innerHTML = this.dataset.label;
        });
    });

    // A field that is being corrected loses its red mark (checkout; the server checks it again anyway)
    $('#checkout-form').on('input change', ':input[name]', function () {
        var err = document.getElementById('err-' + this.name);
        $(this).removeClass('is-invalid');
        if (err) err.classList.remove('d-block');
    });

    // 11. Forms that must be sent only once (pay again, switch to cash on delivery)
    $('body').on('submit', 'form.js-once', function (e) {
        if (this.dataset.sent === '1') { e.preventDefault(); return; }
        this.dataset.sent = '1';
        $(this).find('button[type=submit]').prop('disabled', true);
    });

});