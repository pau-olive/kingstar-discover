"""
Overlay JS injected into the browser for:
  1. Interactive CSS selector picking (product container, next page button, etc.)
  2. Category marking with Alt+1 — user presses Alt+1 to add the current URL
     as a seed category for the discover phase.

Communicates back to Python via window.__ks_* exposed functions.
"""

OVERLAY_JS = r"""
(function() {
  try {
    if (window.__ksOverlayInstalled) return;
    window.__ksOverlayInstalled = true;



    var panelId = '__ks_selector_panel__';

    /* ── Field definitions ─────────────────────────────────────── */
    var fieldDefs = [
        { key: 'sel_container',    label: 'Contenedor producto', color: '#ec4899' },
        { key: 'sel_nombre',       label: 'Nombre producto',     color: '#22c55e' },
        { key: 'sel_precio',       label: 'Precio (listado)',    color: '#f59e0b' },
        { key: 'sel_imagen',       label: 'Imagen producto',     color: '#3b82f6' },
        { key: 'sel_precio_ficha', label: 'Precio (ficha)',      color: '#a855f7' }
    ];

    var indicators = {};
    var anchorElements = {};
    var activePickField = '';

    /* ── Category list (Alt+1 marks) ───────────────────────────── */
    var catStoreKey = '__ks_categories_v1';  // gitleaks:allow (nombre de clave de localStorage)

    function loadCategories() {
        try {
            var raw = sessionStorage.getItem(catStoreKey);
            return raw ? JSON.parse(raw) : [];
        } catch(e) { return []; }
    }
    function saveCategories(list) {
        try { sessionStorage.setItem(catStoreKey, JSON.stringify(list)); } catch(e) {}
        if (typeof window.__ksSaveCategories === 'function') {
            try { window.__ksSaveCategories(JSON.stringify(list)); } catch(e) {}
        }
    }
    function addCategory(url, title) {
        var cats = loadCategories();
        /* avoid duplicates */
        for (var i = 0; i < cats.length; i++) {
            if (cats[i].url === url) return cats;
        }
        cats.push({ url: url, title: title || url });
        saveCategories(cats);
        return cats;
    }
    function removeCategory(index) {
        var cats = loadCategories();
        if (index >= 0 && index < cats.length) {
            cats.splice(index, 1);
            saveCategories(cats);
        }
        return loadCategories();
    }

    /* ── Persistence (sessionStorage) — selectors ──────────────── */
    var storeKey = '__ks_selectors_v1';
    var optionalFieldsKey = '__ks_optional_fields_v1';

    function saveIndicators(data) {
        try { sessionStorage.setItem(storeKey, JSON.stringify(data)); } catch(e) {}
        if (typeof window.__ksSaveSelectors === 'function') {
            try { window.__ksSaveSelectors(JSON.stringify(data)); } catch(e) {}
        }
    }
    function loadIndicators() {
        try {
            var raw = sessionStorage.getItem(storeKey);
            return raw ? JSON.parse(raw) : {};
        } catch(e) { return {}; }
    }
    function setIndicatorField(key, val) {
        var data = loadIndicators();
        data[key] = val;
        indicators = data;
        saveIndicators(data);
        updateIndicatorsStatus();
        syncInputs();
    }
    function getIndicators() { return loadIndicators(); }
    function loadOptionalFields() {
        try {
            var raw = sessionStorage.getItem(optionalFieldsKey);
            if (!raw) return [];
            var data = JSON.parse(raw);
            return Array.isArray(data) ? data : [];
        } catch(e) { return []; }
    }

    indicators = loadIndicators();

    /* ── CSS helpers ───────────────────────────────────────────── */
    function cssEscapeLite(text) {
        return String(text || '').replace(/([ #;?%&,.+*~':"!^$\[\]()=>|\/\\@])/g, '\\$1');
    }
    function isSemanticClass(c) {
        if (!c || c.length < 2) return false;
        if (/[-_][A-Za-z0-9]{5,}$/.test(c) && /[A-Z]/.test(c) && /[a-z]/.test(c) && /\d/.test(c)) return false;
        if (/^[a-f0-9]{8,}$/i.test(c)) return false;
        return true;
    }
    function buildCssSelector(el) {
        if (!el || el.nodeType !== 1) return '';
        var tag = (el.tagName || 'div').toLowerCase();
        /* data-testid is always stable — prefer it over class-based selectors */
        var testid = el.getAttribute ? (el.getAttribute('data-testid') || '') : '';
        if (testid) {
            var tidSel = tag + '[data-testid="' + testid + '"]';
            try { if (document.querySelectorAll(tidSel).length >= 1) return tidSel; } catch(e) {}
        }
        /* id is stable — prefer it when unique */
        var idAttr = (el.id || '').trim();
        if (idAttr && !/^\d/.test(idAttr)) {
            var idSel = '#' + cssEscapeLite(idAttr);
            try { if (document.querySelectorAll(idSel).length === 1) return idSel; } catch(e) {}
            var tagIdSel = tag + idSel;
            try { if (document.querySelectorAll(tagIdSel).length >= 1) return tagIdSel; } catch(e) {}
        }
        var allClasses = String(el.className || '').trim().split(/\s+/).filter(Boolean);
        var semanticClasses = allClasses.filter(isSemanticClass);
        var bestClasses = semanticClasses.length ? semanticClasses : allClasses;
        function trySelector(sel) {
            try { return document.querySelectorAll(sel).length; } catch(e) { return 0; }
        }
        if (bestClasses.length) {
            for (var ci = 0; ci < bestClasses.length; ci++) {
                var cand = tag + '.' + cssEscapeLite(bestClasses[ci]);
                if (trySelector(cand) >= 2) return cand;
            }
            if (bestClasses.length >= 2) {
                var cand2 = tag + '.' + bestClasses.slice(0, 2).map(cssEscapeLite).join('.');
                if (trySelector(cand2) >= 2) return cand2;
            }
        }
        var parent = el.parentElement;
        if (parent && parent !== document.body) {
            var ptag = (parent.tagName || 'div').toLowerCase();
            var pClasses = String(parent.className || '').trim().split(/\s+/).filter(Boolean).filter(isSemanticClass);
            var prefix = ptag;
            if (pClasses.length) prefix = ptag + '.' + cssEscapeLite(pClasses[0]);
            if (bestClasses.length) {
                var cand3 = prefix + ' > ' + tag + '.' + cssEscapeLite(bestClasses[0]);
                if (trySelector(cand3) >= 2) return cand3;
            }
            var cand4 = prefix + ' > ' + tag;
            if (trySelector(cand4) >= 2) return cand4;
            var gp = parent.parentElement;
            if (gp && gp !== document.body) {
                var gtag = (gp.tagName || 'div').toLowerCase();
                var gClasses = String(gp.className || '').trim().split(/\s+/).filter(Boolean).filter(isSemanticClass);
                var gprefix = gtag;
                if (gClasses.length) gprefix = gtag + '.' + cssEscapeLite(gClasses[0]);
                if (bestClasses.length) {
                    var cand5 = gprefix + ' ' + tag + '.' + cssEscapeLite(bestClasses[0]);
                    if (trySelector(cand5) >= 2) return cand5;
                }
            }
        }
        var parts = [];
        var node = el;
        var guard = 0;
        while (node && node.nodeType === 1 && node !== document.body && guard < 4) {
            var nTag = (node.tagName || 'div').toLowerCase();
            var nc = String(node.className || '').trim().split(/\s+/).filter(Boolean).filter(isSemanticClass).slice(0, 2);
            var npart = nTag;
            if (nc.length) npart += '.' + nc.map(cssEscapeLite).join('.');
            parts.unshift(npart);
            node = node.parentElement;
            guard++;
        }
        return parts.join(' > ');
    }

    /* ── Highlight helpers ─────────────────────────────────────── */
    var MARKER_CLASS_PREFIX = '__ks_marker_';
    function ensureMarkerStyles() {
        if (document.getElementById('__ks_marker_styles__')) return;
        var style = document.createElement('style');
        style.id = '__ks_marker_styles__';
        var rules = '';
        for (var i = 0; i < fieldDefs.length; i++) {
            var f = fieldDefs[i];
            rules += '.' + MARKER_CLASS_PREFIX + f.key +
                ' { outline: 3px solid ' + f.color + ' !important; outline-offset: -2px; ' +
                'box-shadow: inset 0 0 0 2px ' + f.color + '44 !important; }\n';
        }
        rules += '.ks-marking-active { cursor: crosshair !important; }\n';
        rules += '.ks-marking-active * { cursor: crosshair !important; pointer-events: auto !important; }\n';
        rules += '.ks-capture-active a[href]:hover { outline: 2px solid #06b6d4 !important; cursor: copy !important; }\n';
        style.textContent = rules;
        document.head.appendChild(style);
    }
    function clearMarkers(fieldKey) {
        var cls = MARKER_CLASS_PREFIX + fieldKey;
        var nodes = document.querySelectorAll('.' + cls);
        for (var i = 0; i < nodes.length; i++) nodes[i].classList.remove(cls);
    }
    function markAllMatchingElements(fieldKey, selector) {
        clearMarkers(fieldKey);
        if (!selector) return 0;
        var cls = MARKER_CLASS_PREFIX + fieldKey;
        try {
            var els = document.querySelectorAll(selector);
            for (var i = 0; i < els.length; i++) els[i].classList.add(cls);
            return els.length;
        } catch(e) { return 0; }
    }
    function showNavButtons(key) {
        var up = panel.querySelector('[data-ks-up="' + key + '"]');
        var dn = panel.querySelector('[data-ks-down="' + key + '"]');
        if (up) up.style.display = '';
        if (dn) dn.style.display = '';
    }
    function hideNavButtons(key) {
        var up = panel.querySelector('[data-ks-up="' + key + '"]');
        var dn = panel.querySelector('[data-ks-down="' + key + '"]');
        if (up) up.style.display = 'none';
        if (dn) dn.style.display = 'none';
    }

    /* ── Build panel ───────────────────────────────────────────── */
    var existing = document.getElementById(panelId);
    if (existing) existing.remove();

    var panel = document.createElement('div');
    panel.id = panelId;
    panel.style.cssText = [
        'position: fixed', 'top: 10px', 'right: 10px', 'z-index: 2147483647',
        'width: 370px', 'max-height: 92vh', 'overflow-y: auto',
        'background: rgba(17,24,39,.95)', 'color: #e5e7eb',
        'font-family: "Segoe UI", sans-serif', 'font-size: 12px',
        'border-radius: 12px', 'padding: 14px', 'box-shadow: 0 8px 32px rgba(0,0,0,.5)',
        'backdrop-filter: blur(8px)', 'border: 1px solid rgba(255,255,255,.1)'
    ].join(';');

    panel.innerHTML = [
        '<div style="font-weight:700;font-size:14px;margin-bottom:10px;color:#89b4fa;">',
        'KingStar — Configuración</div>',

        /* ── Category marking section ── */
        '<div style="background:rgba(6,182,212,.1);border:1px solid #06b6d433;border-radius:8px;padding:10px;margin-bottom:10px;">',
        '  <div style="font-weight:600;font-size:13px;color:#06b6d4;margin-bottom:6px;">',
        '    Categorías a descubrir  <span style="font-size:11px;color:#9aa5ce;font-weight:400;">(selecciona links con ratón + Alt+1)</span>',
        '  </div>',
        '  <div id="__ks_cat_list__" style="max-height:140px;overflow-y:auto;font-size:11px;color:#a6adc8;margin-bottom:4px;">Sin categorías marcadas.</div>',
        '  <div style="font-size:11px;color:#9aa5ce;" id="__ks_cat_count__">0 categorías</div>',
        '</div>',

        /* ── Pagination recording section ── */
        '<div id="__ks_pagin_panel__" style="background:rgba(124,58,237,.1);border:1px solid #7c3aed33;border-radius:8px;padding:10px;margin-bottom:10px;"></div>',

        /* ── Selector status ── */
        '<div id="__ks_indicators_status__" style="margin-bottom:8px;font-size:11px;color:#fca5a5;">',
        'Indicadores pendientes...</div>',
        '<div id="__ks_selector_rows__"></div>',

        /* ── Message area ── */
        '<div id="__ks_msg__" style="margin-top:8px;font-size:11px;color:#a6adc8;min-height:20px;">',
        'Selecciona links con el ratón y pulsa <b>Alt+1</b>, o pulsa <b>Alt+2</b> para capturar todos los links visibles en pantalla. ',
        'Puedes seleccionar varios a la vez. Luego marca los selectores.</div>',

        /* ── Action buttons ── */
        '<div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap;">',
        '  <button id="__ks_undo_btn__" style="cursor:pointer;padding:6px 14px;border:0;border-radius:8px;background:#1f2937;color:#f59e0b;font-weight:600;border:1px solid #f59e0b;">↩ Deshacer</button>',
        '  <button id="__ks_confirm_btn__" style="cursor:pointer;padding:6px 14px;border:0;border-radius:8px;background:#22c55e;color:#000;font-weight:600;">✓ Confirmar todo</button>',
        '  <button id="__ks_clear_btn__" style="cursor:pointer;padding:6px 14px;border:0;border-radius:8px;background:#ef4444;color:#fff;font-weight:600;">Limpiar todo</button>',
        '  <button id="__ks_unlock_btn__" style="cursor:pointer;padding:6px 14px;border:0;border-radius:8px;background:#1f2937;color:#60a5fa;font-weight:600;border:1px solid #60a5fa44;">Desbloquear selección</button>',
        '  <button id="__ks_pierce_btn__" style="cursor:pointer;padding:6px 14px;border:0;border-radius:8px;background:#1f2937;color:#a78bfa;font-weight:600;border:1px solid #a78bfa44;" title="Ignora overlays/backdrops al marcar selectores">Perforar overlays</button>',
        '</div>'
    ].join('');

    document.body.appendChild(panel);
    ensureMarkerStyles();

    /* ── Render category list ──────────────────────────────────── */
    function renderCatList() {
        var container = document.getElementById('__ks_cat_list__');
        var countEl = document.getElementById('__ks_cat_count__');
        var cats = loadCategories();
        if (!container) return;
        if (cats.length === 0) {
            container.innerHTML = '<span style="color:#565876;">Sin categorías marcadas. Pulsa Alt+1.</span>';
        } else {
            var html = '';
            for (var i = 0; i < cats.length; i++) {
                var shortUrl = cats[i].url.replace(/^https?:\/\//, '').substring(0, 60);
                var shortTitle = (cats[i].title || '').substring(0, 40);
                html += '<div style="display:flex;align-items:center;gap:4px;padding:2px 0;border-bottom:1px solid #ffffff10;">' +
                    '<span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="' +
                    cats[i].url.replace(/"/g, '&quot;') + '">' +
                    '<span style="color:#06b6d4;">' + (i+1) + '.</span> ' +
                    (shortTitle ? '<b>' + shortTitle + '</b> — ' : '') +
                    '<span style="color:#7aa2f7;">' + shortUrl + '</span></span>' +
                    '<button data-ks-cat-rm="' + i + '" style="cursor:pointer;padding:1px 5px;border:0;border-radius:4px;background:#ef444433;color:#f7768e;font-size:10px;" title="Quitar">✕</button>' +
                    '</div>';
            }
            container.innerHTML = html;
            /* Attach remove handlers */
            var rmBtns = container.querySelectorAll('[data-ks-cat-rm]');
            for (var j = 0; j < rmBtns.length; j++) {
                (function(btn) {
                    btn.addEventListener('click', function() {
                        var idx = parseInt(btn.getAttribute('data-ks-cat-rm'));
                        removeCategory(idx);
                        renderCatList();
                    });
                })(rmBtns[j]);
            }
        }
        if (countEl) countEl.textContent = cats.length + ' categoría' + (cats.length !== 1 ? 's' : '');
    }
    renderCatList();

    /* ── Render selector rows ──────────────────────────────────── */
    var rowsContainer = document.getElementById('__ks_selector_rows__');
    var data = getIndicators();

    for (var i = 0; i < fieldDefs.length; i++) {
        (function(fd) {
            var row = document.createElement('div');
            row.style.marginBottom = '8px';
            row.innerHTML =
                '<div style="display:flex;align-items:center;gap:6px;margin-bottom:3px;">' +
                    '<span style="width:10px;height:10px;border-radius:99px;background:' + fd.color + ';display:inline-block;"></span>' +
                    '<span style="flex:1;opacity:.95;">' + fd.label + '</span>' +
                    '<button data-ks-mark="' + fd.key + '" style="cursor:pointer;padding:3px 8px;border:0;border-radius:6px;background:#1f2937;color:#fff;font-size:11px;">Marcar</button>' +
                    '<button data-ks-up="' + fd.key + '" title="↑ Padre" style="display:none;cursor:pointer;padding:3px 6px;border:0;border-radius:6px;background:#1f2937;color:#fff;font-size:13px;">↑</button>' +
                    '<button data-ks-down="' + fd.key + '" title="↓ Hijo" style="display:none;cursor:pointer;padding:3px 6px;border:0;border-radius:6px;background:#1f2937;color:#fff;font-size:13px;">↓</button>' +
                '</div>' +
                '<input data-ks-input="' + fd.key + '" type="text" placeholder="Selector CSS..." style="width:100%;padding:4px 6px;border-radius:6px;border:1px solid #555;background:#111827;color:#fff;font-size:11px;box-sizing:border-box;" />';
            rowsContainer.appendChild(row);

            var input = row.querySelector('[data-ks-input="' + fd.key + '"]');
            if (input && data[fd.key]) {
                input.value = data[fd.key];
                markAllMatchingElements(fd.key, data[fd.key]);
                try {
                    var first = document.querySelector(data[fd.key]);
                    if (first) { anchorElements[fd.key] = first; showNavButtons(fd.key); }
                } catch(e) {}
            }
            if (input) {
                input.addEventListener('change', function(ev) {
                    var val = String(ev.target.value || '').trim();
                    setIndicatorField(fd.key, val);
                    if (val) markAllMatchingElements(fd.key, val);
                    try {
                        var first = val ? document.querySelector(val) : null;
                        if (first) { anchorElements[fd.key] = first; showNavButtons(fd.key); }
                        else hideNavButtons(fd.key);
                    } catch(e) {}
                });
            }
            var markBtn = row.querySelector('[data-ks-mark="' + fd.key + '"]');
            if (markBtn) {
                markBtn.addEventListener('click', function() {
                    activePickField = fd.key;
                    document.body.classList.add('ks-marking-active');
                    setMsg('Clic en la web para marcar ' + fd.label + '. ESC para cancelar.');
                });
            }
            var upBtn = row.querySelector('[data-ks-up="' + fd.key + '"]');
            var dnBtn = row.querySelector('[data-ks-down="' + fd.key + '"]');
            if (upBtn) {
                upBtn.addEventListener('click', function(ev) {
                    ev.stopPropagation();
                    var anchor = anchorElements[fd.key];
                    var parent = anchor ? anchor.parentElement : null;
                    if (!parent || parent === document.body || parent === document.documentElement) {
                        setMsg('Ya en el nivel más alto.'); return;
                    }
                    var newSel = buildCssSelector(parent);
                    if (!newSel) { setMsg('No se pudo generar selector.'); return; }
                    anchorElements[fd.key] = parent;
                    setIndicatorField(fd.key, newSel);
                    var inp = panel.querySelector('[data-ks-input="' + fd.key + '"]');
                    if (inp) inp.value = newSel;
                    var cnt = markAllMatchingElements(fd.key, newSel);
                    setMsg('↑ Más amplio (' + cnt + ' elementos): ' + newSel);
                });
            }
            if (dnBtn) {
                dnBtn.addEventListener('click', function(ev) {
                    ev.stopPropagation();
                    var anchor = anchorElements[fd.key];
                    var child = anchor ? anchor.firstElementChild : null;
                    if (!child) { setMsg('Sin hijos.'); return; }
                    var newSel = buildCssSelector(child);
                    if (!newSel) { setMsg('No se pudo generar selector.'); return; }
                    anchorElements[fd.key] = child;
                    setIndicatorField(fd.key, newSel);
                    var inp = panel.querySelector('[data-ks-input="' + fd.key + '"]');
                    if (inp) inp.value = newSel;
                    var cnt = markAllMatchingElements(fd.key, newSel);
                    setMsg('↓ Más específico (' + cnt + ' elementos): ' + newSel);
                });
            }
        })(fieldDefs[i]);
    }

    /* ── Pagination recording ───────────────────────────────────── */
    var paginUrlsKey = '__ks_pagination_urls_v1';  // gitleaks:allow
    var paginTrigKey = '__ks_pagination_analyze_v1';   // set by JS → Python analyzes  // gitleaks:allow
    var paginDescKey = '__ks_pagination_desc_v1';      // set by Python → JS shows result  // gitleaks:allow
    var paginRecKey  = '__ks_pagination_recording_v1';  // gitleaks:allow
    var _paginInterval = null;
    var _paginLastUrl  = '';

    function loadPaginUrls() {
        try { var r = sessionStorage.getItem(paginUrlsKey); return r ? JSON.parse(r) : []; } catch(e) { return []; }
    }
    function savePaginUrls(arr) {
        try { sessionStorage.setItem(paginUrlsKey, JSON.stringify(arr)); } catch(e) {}
    }
    function isPaginRecording() { return sessionStorage.getItem(paginRecKey) === '1'; }
    function paginDesc() {
        try { return sessionStorage.getItem(paginDescKey) || ''; } catch(e) { return ''; }
    }

    function _startPaginInterval() {
        if (_paginInterval) clearInterval(_paginInterval);
        _paginLastUrl = window.location.href;
        _paginInterval = setInterval(function() {
            var url = window.location.href;
            if (url !== _paginLastUrl) {
                _paginLastUrl = url;
                var arr = loadPaginUrls();
                if (arr.indexOf(url) === -1) {
                    arr.push(url);
                    savePaginUrls(arr);
                    // Auto-trigger Python analysis after each new page
                    if (arr.length >= 2) {
                        try { sessionStorage.setItem(paginTrigKey, '1'); } catch(e) {}
                    }
                }
                renderPaginPanel();
            }
            // Also re-render when Python writes back a description
            var desc = paginDesc();
            var shownDesc = document.getElementById('__ks_pg_desc__');
            if (shownDesc && shownDesc.dataset.desc !== desc) {
                shownDesc.dataset.desc = desc;
                renderPaginPanel();
            }
        }, 500);
    }

    function startPaginAnalyze() {
        var current = window.location.href;
        savePaginUrls([current]);
        sessionStorage.setItem(paginRecKey, '1');
        sessionStorage.removeItem(paginTrigKey);
        sessionStorage.removeItem(paginDescKey);
        _startPaginInterval();
        renderPaginPanel();
    }

    function resetPagin() {
        if (_paginInterval) { clearInterval(_paginInterval); _paginInterval = null; }
        sessionStorage.removeItem(paginUrlsKey);
        sessionStorage.removeItem(paginTrigKey);
        sessionStorage.removeItem(paginDescKey);
        sessionStorage.setItem(paginRecKey, '0');
        renderPaginPanel();
    }

    function renderPaginPanel() {
        var container = document.getElementById('__ks_pagin_panel__');
        if (!container) return;
        var arr = loadPaginUrls();
        var recording = isPaginRecording();
        var desc = paginDesc();
        var analyzed = desc.length > 0;

        var html = '<div style="font-weight:600;color:#a78bfa;margin-bottom:5px;font-size:12px;">Paginación automática</div>';

        if (!recording && !analyzed) {
            // Idle state
            html += '<div style="font-size:10px;color:#565876;margin-bottom:6px;">Navega por las páginas de la web y el patrón se detectará automáticamente.</div>';
            html += '<button id="__ks_pg_start__" style="cursor:pointer;padding:5px 14px;border:0;border-radius:6px;background:#4c1d95;color:#a78bfa;font-size:11px;font-weight:600;border:1px solid #7c3aed;">Analizar paginación</button>';
        } else if (recording && !analyzed) {
            // Recording — analyzing
            html += '<div style="font-size:10px;color:#fde68a;margin-bottom:4px;">● Analizando... pasa páginas con el botón "siguiente" de la web.</div>';
            if (arr.length > 0) {
                html += '<div style="max-height:60px;overflow-y:auto;margin-bottom:5px;">';
                for (var i = 0; i < arr.length; i++) {
                    var shortU = arr[i].replace(/^https?:\/\/[^\/]+/, '').substring(0, 52);
                    html += '<div style="font-size:10px;color:' + (i === 0 ? '#86efac' : '#7aa2f7') + ';padding:1px 0;">'
                          + (i+1) + '. ' + shortU + '</div>';
                }
                html += '</div>';
            }
            if (arr.length >= 2) {
                html += '<div style="font-size:10px;color:#a78bfa;">Procesando ' + arr.length + ' páginas...</div>';
            } else {
                html += '<div style="font-size:10px;color:#565876;">Necesito al menos 2 páginas distintas.</div>';
            }
            html += '<button id="__ks_pg_reset__" style="cursor:pointer;margin-top:5px;padding:3px 8px;border:0;border-radius:6px;background:#1f2937;color:#9aa5ce;font-size:10px;border:1px solid #374151;">↩ Empezar de nuevo</button>';
        } else if (analyzed) {
            // Pattern detected — show it
            html += '<div id="__ks_pg_desc__" data-desc="' + desc.replace(/"/g, '&quot;') + '" ';
            html += 'style="font-size:10px;color:#86efac;background:#1a3a1a;border:1px solid #16a34a44;border-radius:6px;padding:6px 8px;margin-bottom:6px;white-space:pre-wrap;line-height:1.5;">';
            html += desc.replace(/</g,'&lt;').replace(/>/g,'&gt;');
            html += '</div>';
            html += '<button id="__ks_pg_reset__" style="cursor:pointer;padding:4px 12px;border:0;border-radius:6px;background:#2e1515;color:#f7768e;font-size:11px;font-weight:600;border:1px solid #f7768e44;">↩ Volver a empezar</button>';
        }

        container.innerHTML = html;

        var s = document.getElementById('__ks_pg_start__');
        if (s) s.addEventListener('click', startPaginAnalyze);
        var r = document.getElementById('__ks_pg_reset__');
        if (r) r.addEventListener('click', resetPagin);
    }

    // Resume interval if recording was active before a page reload.
    // Also record the current page immediately — when pagination uses full-page
    // navigation (not SPA), each reload re-injects this script on the new page.
    // _startPaginInterval() only records URL *changes* from that point, so the
    // page we just landed on would never be saved. We fix that here.
    if (isPaginRecording()) {
        var _resumeArr = loadPaginUrls();
        var _resumeUrl = window.location.href;
        if (_resumeArr.indexOf(_resumeUrl) === -1) {
            _resumeArr.push(_resumeUrl);
            savePaginUrls(_resumeArr);
            if (_resumeArr.length >= 2) {
                try { sessionStorage.setItem(paginTrigKey, '1'); } catch(e) {}
            }
        }
        _startPaginInterval();
    }
    renderPaginPanel();

    /* ── Status helpers ────────────────────────────────────────── */
    function setMsg(txt) {
        var node = document.getElementById('__ks_msg__');
        if (node) node.innerHTML = txt;
    }
    function syncInputs() {
        var data = getIndicators();
        for (var i = 0; i < fieldDefs.length; i++) {
            var inp = panel.querySelector('[data-ks-input="' + fieldDefs[i].key + '"]');
            if (inp && inp !== document.activeElement) inp.value = String(data[fieldDefs[i].key] || '');
        }
    }
    function updateIndicatorsStatus() {
        var node = document.getElementById('__ks_indicators_status__');
        if (!node) return;
        var data = getIndicators();
        var optionalFields = loadOptionalFields();
        var required = ['sel_container'].filter(function(key) {
            return optionalFields.indexOf(key) === -1;
        });
        var missing = required.filter(function(k) { return !data[k]; });
        var cats = loadCategories();
        if (missing.length === 0 && cats.length > 0) {
            node.textContent = optionalFields.indexOf('sel_container') !== -1
                ? '✓ Listo — ' + cats.length + ' categorías.'
                : '✓ Listo — ' + cats.length + ' categorías + selector de contenedor.';
            node.style.color = '#86efac';
        } else {
            var parts = [];
            if (cats.length === 0) parts.push('categorías (Alt+1)');
            if (missing.length > 0) parts.push('selector contenedor');
            node.textContent = 'Pendiente: ' + parts.join(', ');
            node.style.color = '#fca5a5';
        }
    }
    updateIndicatorsStatus();

    /* ── Picking interaction ────────────────────────────────────── */
    var _lastMarkTs = 0;
    function resolvePickTarget(target, preferContainer) {
        if (!target) return null;
        var node = target.nodeType === 1 ? target : target.parentElement;
        if (!node || node.nodeType !== 1) return null;
        if (node.closest && node.closest('#' + panelId)) return null;
        if (preferContainer) {
            /* In pierce mode: walk up preferring structural product containers
               (li, article, [data-testid*="card"], [class*="product"], [class*="item"])
               over bare anchor tags */
            var el = node;
            var bestContainer = null;
            while (el && el !== document.body) {
                var tag = el.tagName ? el.tagName.toLowerCase() : '';
                var cls = (el.className || '').toString().toLowerCase();
                var tid = (el.getAttribute && el.getAttribute('data-testid') || '').toLowerCase();
                var isContainer = (
                    tag === 'li' || tag === 'article' ||
                    cls.indexOf('product') !== -1 || cls.indexOf('item') !== -1 ||
                    cls.indexOf('card') !== -1  || cls.indexOf('tile') !== -1 ||
                    tid === 'article-card' || tid.indexOf('card') !== -1 ||
                    tid.indexOf('product') !== -1
                );
                if (isContainer) { bestContainer = el; break; }
                el = el.parentElement;
            }
            if (bestContainer) return bestContainer;
        }
        return node.closest ? (node.closest('a, button, img, article, li, div, span, h1, h2, h3, h4, h5, h6') || node) : node;
    }
    var _pierceOverlays = false;

    function _isCoverLayer(el) {
        /* Returns true if the element is a transparent cover/stretch layer that
           intercepts clicks but contains no visible text of its own.
           Catches: modal backdrops, position:fixed blankets, AND the common
           pattern of <a class="...Product"> position:absolute that covers the card. */
        if (!el) return false;
        var tag = el.tagName.toLowerCase();
        var cls = (el.className || '').toString().toLowerCase();
        var st  = window.getComputedStyle(el);
        var pos = st.position;

        /* Classic backdrop/overlay by class name */
        if (cls.indexOf('backdrop') !== -1 || cls.indexOf('overlay') !== -1 ||
            cls.indexOf('modal')    !== -1 || cls.indexOf('mask')    !== -1) return true;

        /* position:fixed div with many children = full-screen blanket */
        if (tag === 'div' && pos === 'fixed' && el.children.length > 3) return true;

        /* position:absolute/fixed element with no meaningful own text content
           whose bounding box is large relative to its parent — stretch cover anchor */
        if (pos === 'absolute' || pos === 'fixed') {
            var rect = el.getBoundingClientRect();
            var area = rect.width * rect.height;
            if (area > 2000) {
                /* Check if own visible text is empty (cover link) */
                var visibleText = '';
                for (var ci = 0; ci < el.childNodes.length; ci++) {
                    var cn = el.childNodes[ci];
                    if (cn.nodeType === 3) visibleText += cn.textContent.trim();
                }
                if (visibleText.length < 3) return true;
            }
        }

        /* Notification/badge/overlay divs that sit on top of content with no own text:
           e.g. div.js-notifications, div.js-wishlist-btn, div.floating-btn, etc.
           Detected by: z-index > 0, no own text, and a class containing typical overlay keywords. */
        if (tag === 'div' || tag === 'span') {
            var clsRaw = (el.className || '').toString();
            var overlayKeywords = ['notification', 'wishlist', 'floating', 'badge', 'tooltip',
                                   'popup', 'js-notif', 'js-wish', 'sticky', 'hover-layer'];
            for (var oi = 0; oi < overlayKeywords.length; oi++) {
                if (clsRaw.toLowerCase().indexOf(overlayKeywords[oi]) !== -1) {
                    /* Only skip if it has no own meaningful text */
                    var ownT = (el.textContent || '').trim();
                    if (ownT.length < 3) return true;
                    break;
                }
            }
        }
        return false;
    }

    function _elementFromPointPiercing(x, y) {
        /* Temporarily hide cover layers until we reach real content, up to 15 attempts. */
        var hidden = [];
        var found = null;
        for (var attempt = 0; attempt < 15; attempt++) {
            var el = document.elementFromPoint(x, y);
            if (!el || el === document.documentElement || el === document.body) break;
            if (el.closest && el.closest('#' + panelId)) break;
            if (!_isCoverLayer(el)) { found = el; break; }
            el.style.setProperty('pointer-events', 'none', 'important');
            hidden.push(el);
        }
        /* Restore hidden elements */
        for (var i = 0; i < hidden.length; i++) {
            hidden[i].style.removeProperty('pointer-events');
        }
        return found;
    }

    function onPickClick(ev) {
        if (!activePickField) return;
        var target = ev.target;
        if (!target || (target.closest && target.closest('#' + panelId))) return;
        try { ev.preventDefault(); ev.stopPropagation(); ev.stopImmediatePropagation(); } catch(e) {}
        if (_pierceOverlays) {
            var pierced = _elementFromPointPiercing(ev.clientX, ev.clientY);
            if (pierced) target = pierced;
        }
        var pickTarget = resolvePickTarget(target, _pierceOverlays);
        var selector = buildCssSelector(pickTarget || target);
        if (!selector) { setMsg('No se pudo generar selector.'); return; }
        setIndicatorField(activePickField, selector);
        anchorElements[activePickField] = pickTarget || target;
        showNavButtons(activePickField);
        var cnt = markAllMatchingElements(activePickField, selector);
        _lastMarkTs = Date.now();
        var savedField = activePickField;
        activePickField = '';
        document.body.classList.remove('ks-marking-active');
        setMsg('Selector guardado para ' + savedField + ' (' + cnt + ' elementos).');
    }
    function onMarkingGuard(ev) {
        if (!activePickField && !(Date.now() - _lastMarkTs < 400)) return;
        var target = ev.target;
        if (!target) return;
        if (target.closest && target.closest('#' + panelId)) return;
        try { ev.preventDefault(); ev.stopPropagation(); ev.stopImmediatePropagation(); } catch(e) {}
    }
    document.addEventListener('pointerdown', onPickClick, true);
    document.addEventListener('click', onMarkingGuard, true);
    document.addEventListener('mousedown', onMarkingGuard, true);
    document.addEventListener('mouseup', onMarkingGuard, true);
    document.addEventListener('auxclick', onMarkingGuard, true);

    /* ── Keyboard: ESC to cancel pick, Alt+1 to capture selected links, Alt+2 to capture ALL links ── */
    document.addEventListener('keydown', function(ev) {
        if (ev.key === 'Escape' && activePickField) {
            activePickField = '';
            document.body.classList.remove('ks-marking-active');
            setMsg('Marcado cancelado.');
            return;
        }

        /* Alt+2 → force capture ALL links in the current viewport/page (for unselectable menus) */
        if (ev.altKey && (ev.key === '2' || ev.code === 'Digit2')) {
            ev.preventDefault();
            var added = 0;
            var existingUrls = {};
            var existing = loadCategories();
            for (var e = 0; e < existing.length; e++) existingUrls[existing[e].url] = true;
            
            var toAdd = [];
            // Let's get links that are currently VISIBLE on screen
            var allLinks = document.querySelectorAll('a[href]');
            for (var i = 0; i < allLinks.length; i++) {
                var link = allLinks[i];
                if (link.closest && link.closest('#' + panelId)) continue;
                
                var rect = link.getBoundingClientRect();
                var isVisible = (
                    rect.top >= 0 &&
                    rect.left >= 0 &&
                    rect.bottom <= (window.innerHeight || document.documentElement.clientHeight) &&
                    rect.right <= (window.innerWidth || document.documentElement.clientWidth) &&
                    rect.width > 0 &&
                    rect.height > 0
                );
                
                if (isVisible && !existingUrls[link.href]) {
                    // Try to get meaningful text
                    var t = (link.textContent || '').trim().replace(/\s+/g, ' ').substring(0, 80);
                    if (!t) t = link.href.split('/').filter(Boolean).pop() || link.href;
                    if (t.length > 5) { // Avoid tiny icon links
                        toAdd.push({ url: link.href, title: t });
                        existingUrls[link.href] = true;
                    }
                }
            }
            
            for (var j = 0; j < toAdd.length; j++) {
                addCategory(toAdd[j].url, toAdd[j].title);
                added++;
            }
            
            renderCatList();
            updateIndicatorsStatus();
            var total = loadCategories().length;
            if (added > 0) {
                setMsg('✓ ' + added + ' link(s) VISIBLES añadidos con Alt+2 (' + total + ' total). Borra los que no quieras en la X.');
            } else {
                setMsg('Aviso: No se encontraron links visibles nuevos en pantalla.');
            }
            var catBox = document.getElementById('__ks_cat_list__');
            if (catBox) {
                catBox.style.background = '#f59e0b22'; // Orange flash for Alt+2
                setTimeout(function() { catBox.style.background = ''; }, 500);
            }
            return;
        }

        /* Alt+1 → capture all links inside the current browser text selection */
        if (ev.altKey && (ev.key === '1' || ev.code === 'Digit1')) {
            ev.preventDefault();
            var sel = window.getSelection();
            var added = 0;
            if (sel && sel.rangeCount > 0 && sel.toString().trim().length > 0) {
                var existingUrls = {};
                var existing = loadCategories();
                for (var e = 0; e < existing.length; e++) existingUrls[existing[e].url] = true;
                var allLinks = document.querySelectorAll('a[href]');
                var toAdd = [];
                for (var i = 0; i < allLinks.length; i++) {
                    var link = allLinks[i];
                    if (link.closest && link.closest('#' + panelId)) continue;
                    if (!existingUrls[link.href] && sel.containsNode(link, true)) {
                        var t = (link.textContent || '').trim().replace(/\s+/g, ' ').substring(0, 80) || link.href;
                        toAdd.push({ url: link.href, title: t });
                        existingUrls[link.href] = true;
                    }
                }
                for (var j = 0; j < toAdd.length; j++) {
                    addCategory(toAdd[j].url, toAdd[j].title);
                    added++;
                }
            }
            renderCatList();
            updateIndicatorsStatus();
            var total = loadCategories().length;
            if (added > 0) {
                setMsg('✓ ' + added + ' link(s) añadidos (' + total + ' total).');
            } else {
                setMsg('Aviso: Selecciona links con el ratón y pulsa Alt+1.');
            }
            var catBox = document.getElementById('__ks_cat_list__');
            if (catBox) {
                catBox.style.background = '#06b6d422';
                setTimeout(function() { catBox.style.background = ''; }, 500);
            }
        }
    });

    /* ── Confirm / Clear buttons ───────────────────────────────── */
    var confirmBtn = document.getElementById('__ks_confirm_btn__');
    var clearBtn = document.getElementById('__ks_clear_btn__');

    if (confirmBtn) {
        confirmBtn.addEventListener('click', function() {
            var data = getIndicators();
            var cats = loadCategories();
            var optionalFields = loadOptionalFields();
            var requiresContainer = optionalFields.indexOf('sel_container') === -1;

            /* Show exactly what's missing in big red text */
            var problems = [];
            if (cats.length === 0) problems.push('✗ No hay categorías (selecciona links con ratón + Alt+1)');
            if (requiresContainer && !data['sel_container']) problems.push('✗ Falta selector "Contenedor producto" (pulsa Marcar y haz clic en un producto)');
            var paginDesc = (function() { try { return sessionStorage.getItem('__ks_pagination_desc_v1') || ''; } catch(e) { return ''; } })();
            var paginRec  = (function() { try { return sessionStorage.getItem('__ks_pagination_recording_v1') === '1'; } catch(e) { return false; } })();
            if (!paginDesc && !paginRec) problems.push('✗ Falta paginación — navega entre páginas de categoría para que se detecte automáticamente, o usa el botón "Analizar paginación"');

            if (problems.length > 0) {
                var msgNode = document.getElementById('__ks_msg__');
                if (msgNode) {
                    msgNode.innerHTML = problems.join('<br>');
                    msgNode.style.color = '#f7768e';
                    msgNode.style.fontWeight = '600';
                    msgNode.style.fontSize = '12px';
                    msgNode.style.background = '#f7768e18';
                    msgNode.style.border = '1px solid #f7768e44';
                    msgNode.style.borderRadius = '6px';
                    msgNode.style.padding = '6px';
                }
                confirmBtn.style.background = '#ef4444';
                confirmBtn.style.color = '#fff';
                setTimeout(function() {
                    confirmBtn.style.background = '#22c55e';
                    confirmBtn.style.color = '#000';
                }, 2000);
                return;
            }

            /* Build combined payload */
            var payload = {};
            for (var k in data) { if (data.hasOwnProperty(k)) payload[k] = data[k]; }
            payload.__categories = cats;

            /* Save to sessionStorage for Python polling */
            try { sessionStorage.setItem('__ks_confirmed_v1', JSON.stringify(payload)); } catch(e) { alert('Error sessionStorage: ' + e); }

            confirmBtn.style.background = '#7aa2f7';
            confirmBtn.textContent = 'Procesando...';
            confirmBtn.disabled = true;
            setMsg('✓ Confirmado (' + cats.length + ' categorías). Cerrando navegador...');
        });
    }

    if (clearBtn) {
        clearBtn.addEventListener('click', function() {
            sessionStorage.removeItem(storeKey);
            sessionStorage.removeItem(catStoreKey);
            indicators = {};
            for (var i = 0; i < fieldDefs.length; i++) {
                clearMarkers(fieldDefs[i].key);
                hideNavButtons(fieldDefs[i].key);
                var inp = panel.querySelector('[data-ks-input="' + fieldDefs[i].key + '"]');
                if (inp) inp.value = '';
            }
            anchorElements = {};
            renderCatList();
            updateIndicatorsStatus();
            setMsg('Todo limpiado.');
            if (typeof window.__ksSaveSelectors === 'function') {
                try { window.__ksSaveSelectors('{}'); } catch(e) {}
            }
            if (typeof window.__ksSaveCategories === 'function') {
                try { window.__ksSaveCategories('[]'); } catch(e) {}
            }
        });
    }

    /* ── Unlock selection — remove page CSS blocks on user-select/pointer-events ── */
    var unlockBtn = document.getElementById('__ks_unlock_btn__');
    if (unlockBtn) {
        unlockBtn.addEventListener('click', function() {
            var styleId = '__ks_unlock_style__';
            if (document.getElementById(styleId)) {
                document.getElementById(styleId).remove();
                unlockBtn.style.background = '#1f2937';
                unlockBtn.style.color = '#60a5fa';
                unlockBtn.style.borderColor = '#60a5fa44';
                unlockBtn.textContent = 'Desbloquear selección';
                setMsg('Selección de texto desactivada.');
                return;
            }
            var s = document.createElement('style');
            s.id = styleId;
            s.textContent = [
                '* { user-select: text !important; -webkit-user-select: text !important; }',
                '* { pointer-events: auto !important; }',
                '::selection { background: #3b82f6 !important; color: #fff !important; }'
            ].join(' ');
            document.head.appendChild(s);
            /* Kill common JS selection-block patterns: oncopy/onselectstart/onmousedown on document/body */
            try { document.onselectstart = null; document.oncopy = null; document.onmousedown = null; } catch(e) {}
            try { document.body.onselectstart = null; document.body.oncopy = null; document.body.onmousedown = null; } catch(e) {}
            unlockBtn.style.background = '#1e3a5f';
            unlockBtn.style.color = '#93c5fd';
            unlockBtn.style.borderColor = '#60a5fa';
            unlockBtn.textContent = 'Volver a bloquear';
            setMsg('✓ Selección de texto desbloqueada. Pulsa de nuevo para restaurar.');
        });
    }

    /* ── Pierce overlays toggle ──────────────────────────────────── */
    var pierceBtn = document.getElementById('__ks_pierce_btn__');
    if (pierceBtn) {
        pierceBtn.addEventListener('click', function() {
            _pierceOverlays = !_pierceOverlays;
            if (_pierceOverlays) {
                pierceBtn.style.background = '#2d1b69';
                pierceBtn.style.color = '#c4b5fd';
                pierceBtn.style.borderColor = '#a78bfa';
                pierceBtn.textContent = 'Perforar overlays: ON';
                setMsg('Modo perforar activo: los clics ignorarán backdrops y overlays.');
            } else {
                pierceBtn.style.background = '#1f2937';
                pierceBtn.style.color = '#a78bfa';
                pierceBtn.style.borderColor = '#a78bfa44';
                pierceBtn.textContent = 'Perforar overlays';
                setMsg('Modo perforar desactivado.');
            }
        });
    }

    /* ── Undo — remove last added category ───────────────────────── */
    var undoBtn = document.getElementById('__ks_undo_btn__');
    if (undoBtn) {
        undoBtn.addEventListener('click', function() {
            var cats = loadCategories();
            if (cats.length === 0) { setMsg('No hay categorías para deshacer.'); return; }
            var removed = cats.pop();
            saveCategories(cats);
            renderCatList();
            updateIndicatorsStatus();
            setMsg('↩ Eliminado: ' + (removed.title || removed.url).substring(0, 60));
        });
    }
  } catch(err) { console.error('[KINGSTAR OVERLAY ERROR]', err); }
})();
"""
