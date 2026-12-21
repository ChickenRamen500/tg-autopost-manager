/* TG Autopost v2 — браузер локальных файлов (JSON-прокси к старому приложению) */
(function () {
    "use strict";

    var state = {
        root: 0, path: "", sort: "name", page: 1, perPage: 60,
        hideSent: true, roots: [], selected: {},
    };

    var els = {};

    async function api(url, opts) {
        var r = await fetch(url, opts);
        var data = null;
        try { data = await r.json(); } catch (e) { /* not json */ }
        if (!r.ok) {
            throw new Error((data && data.detail) || ("HTTP " + r.status));
        }
        return data;
    }

    function esc(s) {
        return String(s).replace(/[&<>"']/g, function (c) {
            return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
        });
    }
    function humanSize(n) {
        if (!n && n !== 0) return "";
        if (n < 1024) return n + " Б";
        if (n < 1024 * 1024) return (n / 1024).toFixed(0) + " КБ";
        if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " МБ";
        return (n / 1024 / 1024 / 1024).toFixed(2) + " ГБ";
    }
    function icon(name) { return window.TG2.icon(name); }

    /* ---------- список ---------- */
    async function load() {
        els.status.textContent = "Загрузка…";
        var q = new URLSearchParams({
            path: state.path, root: String(state.root), sort: state.sort,
            page: String(state.page), per_page: String(state.perPage),
            hide_sent: state.hideSent ? "1" : "0",
        });
        try {
            var d = await api("/px/files/list?" + q);
            render(d);
            els.status.textContent = "";
        } catch (e) {
            els.status.textContent = "";
            els.files.innerHTML = "";
            els.folders.innerHTML = "";
            window.TG2.toast("Не удалось загрузить файлы: " + e.message, "err");
        }
    }

    function render(d) {
        state.roots = d.roots || state.roots;

        /* хлебные крошки */
        els.crumbs.innerHTML = "";
        var mk = function (label, path, current) {
            var b = document.createElement("span");
            b.className = "crumb-part" + (current ? " current" : "");
            b.textContent = label;
            b.onclick = function () { state.path = path; state.page = 1; load(); };
            return b;
        };
        var rootName = (state.roots[state.root] || {}).path || "/";
        els.crumbs.appendChild(mk(rootName, "", !state.path));
        if (state.path) {
            var parts = state.path.split("/").filter(Boolean);
            var acc = "";
            parts.forEach(function (p, i) {
                acc += (acc ? "/" : "") + p;
                els.crumbs.appendChild(Object.assign(document.createElement("span"), { className: "crumb-sep", textContent: "/" }));
                els.crumbs.appendChild(mk(p, acc, i === parts.length - 1));
            });
        }

        /* папки */
        els.folders.innerHTML = "";
        (d.directories || []).forEach(function (dir) {
            var b = document.createElement("button");
            b.type = "button";
            b.className = "folder-chip";
            b.innerHTML = icon("folder") + "<span></span>";
            b.querySelector("span").textContent = dir.name;
            b.onclick = function () {
                state.path = state.path ? state.path + "/" + dir.name : dir.name;
                state.page = 1; load();
            };
            els.folders.appendChild(b);
        });

        /* файлы */
        els.files.innerHTML = "";
        (d.files || []).forEach(function (f) {
            var card = document.createElement("div");
            card.className = "file-card";
            if (state.selected[f.relative_path]) card.classList.add("selected");
            var media;
            if (f.file_type === "video" || f.file_type === "gif") {
                media = '<video preload="metadata" muted src="/px/files/preview?root=' + state.root + "&path=" + encodeURIComponent(f.relative_path) + '"></video>';
            } else if (f.file_type === "photo") {
                media = '<img loading="lazy" src="/px/files/preview?root=' + state.root + "&path=" + encodeURIComponent(f.relative_path) + '" alt="">';
            } else {
                media = icon("file");
            }
            card.innerHTML =
                '<span class="fc-check">' + icon("check") + "</span>" +
                (f.sent ? '<span class="fc-badge">sent</span>' : (f.queued ? '<span class="fc-badge q">в очереди</span>' : "")) +
                '<div class="fc-media">' + media + "</div>" +
                '<div class="fc-name" title="' + esc(f.name) + " · " + humanSize(f.size) + '">' + esc(f.name) + "</div>";
            card.onclick = function (ev) {
                if (ev.target.closest(".fc-media") === null && ev.target !== card) return;
                toggleSelect(f, card);
            };
            card.querySelector(".fc-media").addEventListener("dblclick", function () {
                window.open("/px/files/preview?root=" + state.root + "&path=" + encodeURIComponent(f.relative_path), "_blank");
            });
            els.files.appendChild(card);
        });

        if (!(d.files || []).length && !(d.directories || []).length) {
            els.files.innerHTML = '<div class="empty" style="grid-column:1/-1">' +
                '<div class="empty-icon">' + icon("folder") + "</div>" +
                '<div class="empty-title">Папка пуста</div>' +
                '<div class="empty-hint">Скройте «добавленные» или откройте другую папку.</div></div>';
        }

        /* футер */
        var totalShown = (d.files || []).length;
        if (d.total_pages > 1 || totalShown) {
            els.footer.hidden = false;
            els.meta.textContent = d.total + " файлов" +
                (d.sent_count ? " · отправлено: " + d.sent_count : "") +
                (d.queued_count ? " · в очередях: " + d.queued_count : "");
            els.pagination.innerHTML = "";
            for (var p = 1; p <= Math.min(d.total_pages, 30); p++) {
                (function (pp) {
                    var a = document.createElement("button");
                    a.type = "button";
                    a.className = "pg" + (pp === d.page ? " current" : "");
                    a.textContent = String(pp);
                    a.onclick = function () { state.page = pp; load(); };
                    els.pagination.appendChild(a);
                })(p);
            }
        } else {
            els.footer.hidden = true;
        }
    }

    /* ---------- выбор файлов ---------- */
    function toggleSelect(f, card) {
        if (state.selected[f.relative_path]) {
            delete state.selected[f.relative_path];
            card.classList.remove("selected");
        } else {
            state.selected[f.relative_path] = f;
            card.classList.add("selected");
        }
        renderSelected();
    }
    function renderSelected() {
        var keys = Object.keys(state.selected);
        els.selCount.textContent = String(keys.length);
        els.selFiles.innerHTML = "";
        keys.forEach(function (k) {
            var f = state.selected[k];
            var row = document.createElement("div");
            row.className = "selected-file";
            row.innerHTML = "<b></b><span></span>";
            row.querySelector("b").textContent = f.name;
            row.querySelector("span").textContent = humanSize(f.size);
            els.selFiles.appendChild(row);
        });
        els.addBtn.disabled = keys.length === 0;
    }

    /* ---------- добавление ---------- */
    async function addSelected() {
        var keys = Object.keys(state.selected);
        if (!keys.length) return;
        els.addBtn.disabled = true;
        els.addBtn.textContent = "Добавление…";
        try {
            var payload = {
                files: keys,
                root: state.root,
                queue_id: els.addQueue.value ? parseInt(els.addQueue.value, 10) : null,
                as_album: els.addAlbum.checked,
                title: els.addTitle.value || null,
                needs_processing: els.addProcessing.checked,
            };
            var r = await api("/px/files/add", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            if (r.created > 0) {
                window.TG2.toast("Добавлено постов: " + r.created + (r.media_group_id ? " (альбом)" : ""), "ok");
            } else {
                window.TG2.toast("Не добавлено ни одного поста", "err");
            }
            (r.errors || []).forEach(function (e) { window.TG2.toast(e, "err"); });
            state.selected = {};
            renderSelected();
            load();
        } catch (e) {
            window.TG2.toast("Ошибка добавления: " + e.message, "err");
        }
        els.addBtn.disabled = Object.keys(state.selected).length === 0;
        els.addBtn.innerHTML = icon("upload") + " Добавить";
    }

    /* ---------- mkdir / move_sent ---------- */
    async function mkdir(name) {
        try {
            await api("/px/files/mkdir", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ root: state.root, path: state.path, name: name }),
            });
            window.TG2.toast("Папка создана", "ok");
            load();
        } catch (e) { window.TG2.toast(e.message, "err"); }
    }
    async function moveSent() {
        if (!window.confirm("Переместить ОТПРАВЛЕННЫЕ файлы этой папки в подпапку sent/?")) return;
        try {
            var q = new URLSearchParams({ path: state.path, root: String(state.root), per_page: "120", hide_sent: "0" });
            var d = await api("/px/files/list?" + q);
            var files = (d.sent_files || []).slice(0, 500);
            if (!files.length) { window.TG2.toast("Отправленных файлов в папке нет", "info"); return; }
            var r = await api("/px/files/move_sent", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ root: state.root, files: files }),
            });
            window.TG2.toast("Перемещено: " + r.moved + (r.errors && r.errors.length ? " · ошибок: " + r.errors.length : ""), r.moved ? "ok" : "err");
            load();
        } catch (e) { window.TG2.toast(e.message, "err"); }
    }

    /* ---------- корни ---------- */
    async function loadRoots() {
        try {
            var d = await api("/px/files/roots");
            state.roots = d.roots || [];
            renderRoots();
        } catch (e) { /* тихо */ }
    }
    function renderRoots() {
        els.rootsList.innerHTML = "";
        state.roots.forEach(function (r, i) {
            var row = document.createElement("div");
            row.className = "root-row";
            row.innerHTML = "<span class='mono'></span>";
            row.querySelector("span").textContent = r.path + (i === state.root ? "  (текущая)" : "");
            var del = document.createElement("button");
            del.type = "button";
            del.className = "icon-btn danger";
            del.innerHTML = icon("x");
            del.title = "Убрать папку из списка";
            del.onclick = async function () {
                try {
                    await api("/px/files/roots/remove", {
                        method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ path: r.path }),
                    });
                    window.TG2.toast("Папка убрана", "ok");
                    loadRoots(); load();
                } catch (e) { window.TG2.toast(e.message, "err"); }
            };
            row.appendChild(del);
            els.rootsList.appendChild(row);
        });
    }
    async function addRoot(path) {
        els.rootsChoice.hidden = true;
        try {
            var r = await api("/px/files/roots/add", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ path: path }),
            });
            if (r.needs_choice) {
                els.rootsChoice.hidden = false;
                els.rootsChoice.innerHTML = "";
                window.TG2.toast("Найдено несколько папок — выберите одну:", "info");
                r.matches.forEach(function (m) {
                    var b = document.createElement("button");
                    b.type = "button";
                    b.textContent = m.container_path;
                    b.onclick = function () { addRoot(m.container_path); };
                    els.rootsChoice.appendChild(b);
                });
                return;
            }
            window.TG2.toast("Папка добавлена", "ok");
            els.rootsChoice.hidden = true;
            els.rootsAddInput.value = "";
            loadRoots();
            load();
        } catch (e) {
            window.TG2.toast(e.message, "err");
        }
    }

    /* ---------- init ---------- */
    document.addEventListener("DOMContentLoaded", function () {
        els = {
            crumbs: document.getElementById("breadcrumbs"),
            folders: document.getElementById("folders-list"),
            files: document.getElementById("files-list"),
            status: document.getElementById("files-status"),
            footer: document.getElementById("files-footer"),
            meta: document.getElementById("files-meta"),
            pagination: document.getElementById("files-pagination"),
            selCount: document.getElementById("sel-count"),
            selFiles: document.getElementById("selected-files"),
            addBtn: document.getElementById("add-btn"),
            addQueue: document.getElementById("add-queue"),
            addAlbum: document.getElementById("add-album"),
            addTitle: document.getElementById("add-title"),
            addProcessing: document.getElementById("add-processing"),
            hideSent: document.getElementById("hide-sent"),
            sortSel: document.getElementById("sort-sel"),
            rootsList: document.getElementById("roots-list"),
            rootsAddInput: document.getElementById("roots-add-path"),
            rootsChoice: document.getElementById("roots-choice"),
        };
        if (!els.files) return;

        els.hideSent.addEventListener("change", function () {
            state.hideSent = els.hideSent.checked; state.page = 1; load();
        });
        els.sortSel.addEventListener("change", function () {
            state.sort = els.sortSel.value; state.page = 1; load();
        });
        els.addBtn.addEventListener("click", addSelected);

        document.getElementById("btn-mkdir").addEventListener("click", function () {
            var dlg = document.getElementById("dlg-mkdir");
            if (dlg.showModal) dlg.showModal();
        });
        document.getElementById("mkdir-form").addEventListener("submit", function (e) {
            e.preventDefault();
            var name = document.getElementById("mkdir-name").value.trim();
            if (name) {
                mkdir(name);
                document.getElementById("mkdir-name").value = "";
                document.getElementById("dlg-mkdir").close();
            }
        });
        document.getElementById("btn-move-sent").addEventListener("click", moveSent);
        document.getElementById("btn-roots").addEventListener("click", function () {
            var dlg = document.getElementById("dlg-roots");
            if (dlg.showModal) dlg.showModal();
            loadRoots();
        });
        document.getElementById("roots-add-form").addEventListener("submit", function (e) {
            e.preventDefault();
            var v = els.rootsAddInput.value.trim();
            if (v) addRoot(v);
        });

        loadRoots();
        load();
    });
})();
