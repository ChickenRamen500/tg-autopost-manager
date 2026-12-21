/* TG Autopost v2 — клиентская логика (vanilla JS, без зависимостей) */
(function () {
    "use strict";

    var ICONS = {
        x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
        check: '<path d="M20 6 9 17l-5-5"/>',
        alert: '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
        info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>'
    };
    function icon(name) {
        return '<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + (ICONS[name] || ICONS.info) + "</svg>";
    }
    window.TG2 = { icon: icon, toast: toast, thumbFail: thumbFail };

    /* Превью не загрузилось (старое приложение недоступно/файл удалён) —
       заменяем на аккуратную заглушку с иконкой типа. */
    function thumbFail(el) {
        var holder = el.parentElement;
        if (!holder || !holder.classList.contains("thumb")) return;
        holder.classList.add("thumb-empty");
        holder.innerHTML = icon(holder.dataset.fallback === "video" ? "video" : "image");
    }

    /* ---------- Тосты ---------- */
    var toastsBox = null;
    function toast(message, kind) {
        if (!toastsBox) {
            toastsBox = document.getElementById("toasts") || document.body;
        }
        var el = document.createElement("div");
        el.className = "toast " + (kind || "info");
        el.innerHTML = icon(kind === "ok" ? "check" : kind === "err" ? "alert" : "info")
            + "<span></span>";
        el.querySelector("span").textContent = message;
        toastsBox.appendChild(el);
        setTimeout(function () { el.style.opacity = "0"; el.style.transition = "opacity .3s"; }, 4200);
        setTimeout(function () { el.remove(); }, 4600);
    }

    /* Флеш из query-string (?msg=/?err=) -> тост + чистка URL */
    function urlToast() {
        var params = new URLSearchParams(window.location.search);
        var msg = params.get("msg"), err = params.get("err");
        if (msg) toast(msg, "ok");
        if (err) toast(err, "err");
        if (msg || err) {
            params.delete("msg"); params.delete("err");
            var qs = params.toString();
            window.history.replaceState(null, "", window.location.pathname + (qs ? "?" + qs : ""));
        }
    }

    /* ---------- Подтверждение разрушающих действий ---------- */
    function setupConfirm() {
        document.addEventListener("submit", function (e) {
            var f = e.target;
            if (f instanceof HTMLFormElement && f.dataset.confirm) {
                if (!window.confirm(f.dataset.confirm)) { e.preventDefault(); }
            }
        });
    }

    /* ---------- Меню (details) ---------- */
    function setupMenus() {
        document.addEventListener("click", function (e) {
            document.querySelectorAll("details.menu[open]").forEach(function (d) {
                if (!d.contains(e.target)) d.removeAttribute("open");
            });
        });
        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape") {
                document.querySelectorAll("details.menu[open]").forEach(function (d) {
                    d.removeAttribute("open");
                });
            }
        });
    }

    /* ---------- Диалоги ---------- */
    function setupDialogs() {
        document.addEventListener("click", function (e) {
            var openBtn = e.target.closest("[data-dialog-open]");
            if (openBtn) {
                var dlg = document.getElementById(openBtn.dataset.dialogOpen);
                if (dlg && dlg.showModal) {
                    dlg.showModal();
                    var first = dlg.querySelector("input:not([type=hidden]), select");
                    if (first) setTimeout(function () { first.focus(); }, 50);
                }
                return;
            }
            var closeBtn = e.target.closest("[data-close]");
            if (closeBtn) {
                var d = closeBtn.closest("dialog");
                if (d) d.close();
            }
        });
    }

    /* ---------- Bulk-выделение ---------- */
    function selectedBulkValues() {
        return Array.prototype.map.call(
            document.querySelectorAll(".js-bulk:checked"),
            function (cb) { return cb.value; }
        );
    }
    function fillBulkTargets(container, values) {
        container.innerHTML = "";
        values.forEach(function (v) {
            var inp = document.createElement("input");
            inp.type = "hidden"; inp.name = "targets"; inp.value = v;
            container.appendChild(inp);
        });
    }
    function setupBulk() {
        var bar = document.getElementById("bulkbar");
        var count = document.getElementById("bulk-count");
        if (!bar) return;

        function refresh() {
            var sel = document.querySelectorAll(".js-bulk:checked");
            bar.hidden = sel.length === 0;
            if (count) count.textContent = String(sel.length);
            var master = document.querySelector("[data-bulk-master]");
            if (master) {
                var all = document.querySelectorAll(".js-bulk");
                master.checked = all.length > 0 && sel.length === all.length;
            }
        }
        document.addEventListener("change", function (e) {
            if (e.target.classList && (e.target.classList.contains("js-bulk") || e.target.hasAttribute("data-bulk-master"))) {
                if (e.target.hasAttribute("data-bulk-master")) {
                    document.querySelectorAll(".js-bulk").forEach(function (cb) { cb.checked = e.target.checked; });
                }
                refresh();
            }
        });
        var clear = document.getElementById("bulk-clear");
        if (clear) clear.addEventListener("click", function () {
            document.querySelectorAll(".js-bulk:checked").forEach(function (cb) { cb.checked = false; });
            refresh();
        });
        /* перед отправкой bulk-форм — скопировать выделение в hidden targets[] */
        document.querySelectorAll('.bulkbar form[data-bulk-targets], form [data-bulk-targets]').forEach(function () {});
        document.addEventListener("submit", function (e) {
            var f = e.target;
            if (!(f instanceof HTMLFormElement)) return;
            var holder = f.querySelector("[data-bulk-targets]");
            if (holder) fillBulkTargets(holder, selectedBulkValues());
        });
        /* кнопка массового skip на странице обработки */
        var skipBtn = document.getElementById("batch-skip-btn");
        if (skipBtn) {
            skipBtn.addEventListener("click", function () {
                var form = document.getElementById("batch-skip-form");
                var holder = form.querySelector("[data-bulk-targets]");
                var ids = Array.prototype.map.call(
                    document.querySelectorAll(".js-proc:checked"),
                    function (cb) { return cb.value; }
                );
                if (!ids.length) return;
                holder.innerHTML = "";
                ids.forEach(function (id) {
                    var inp = document.createElement("input");
                    inp.type = "hidden"; inp.name = "post_ids"; inp.value = id;
                    holder.appendChild(inp);
                });
            });
            skipBtn.style.display = "none"; /* заменяем bulk-панелью */
        }
        var procBar = document.getElementById("proc-bulkbar");
        /* страница обработки: своя мини-панель */
        var procSel = document.querySelectorAll(".js-proc");
        if (procSel.length) {
            if (!procBar) {
                procBar = document.createElement("div");
                procBar.id = "proc-bulkbar";
                procBar.className = "bulkbar";
                procBar.hidden = true;
                procBar.innerHTML = '<span class="bulk-count">Выбрано: <b id="proc-count">0</b></span>' +
                    '<button type="button" class="btn btn-primary btn-sm" id="proc-skip-btn">' + icon("send") + ' Без обработки</button>' +
                    '<button type="button" class="icon-btn" id="proc-clear" title="Снять выделение">' + icon("x") + "</button>";
                document.body.appendChild(procBar);
                document.getElementById("proc-skip-btn").addEventListener("click", function () {
                    var form = document.getElementById("batch-skip-form");
                    if (!form) return;
                    var holder = form.querySelector("[data-bulk-targets]");
                    var ids = Array.prototype.map.call(
                        document.querySelectorAll(".js-proc:checked"), function (cb) { return cb.value; }
                    );
                    holder.innerHTML = "";
                    ids.forEach(function (id) {
                        var inp = document.createElement("input");
                        inp.type = "hidden"; inp.name = "post_ids"; inp.value = id;
                        holder.appendChild(inp);
                    });
                    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
                    form.submit();
                });
                document.getElementById("proc-clear").addEventListener("click", function () {
                    document.querySelectorAll(".js-proc:checked").forEach(function (cb) { cb.checked = false; });
                    refreshProc();
                });
            }
        }
        function refreshProc() {
            var sel = document.querySelectorAll(".js-proc:checked");
            var b = document.getElementById("proc-bulkbar");
            if (b) {
                b.hidden = sel.length === 0;
                var c = document.getElementById("proc-count");
                if (c) c.textContent = String(sel.length);
            }
        }
        document.addEventListener("change", function (e) {
            if (e.target.classList && e.target.classList.contains("js-proc")) refreshProc();
            if (e.target.hasAttribute && e.target.hasAttribute("data-bulk-master")) {
                var scope = e.target.closest("table") || document;
                scope.querySelectorAll(".js-proc, .js-bulk").forEach(function (cb) { cb.checked = e.target.checked; });
                refresh();
                refreshProc();
            }
        });
        refresh();
        refreshProc();
    }

    /* ---------- Диалоги назначения/статуса ---------- */
    function setupPostDialogs() {
        document.addEventListener("click", function (e) {
            var btn = e.target.closest("[data-assign]");
            if (btn) {
                var dlg = document.getElementById("dlg-assign");
                if (!dlg) return;
                var target = btn.dataset.assign;
                var holder = document.getElementById("assign-targets");
                holder.innerHTML = "";
                var inp = document.createElement("input");
                inp.type = "hidden"; inp.name = "targets"; inp.value = target;
                holder.appendChild(inp);
                var isGroup = target.indexOf("group:") === 0;
                document.getElementById("assign-sub").textContent = isGroup
                    ? "Весь альбом будет назначен в выбранную очередь целиком."
                    : "Пост будет назначен в выбранную очередь и начнёт отправляться по её интервалу.";
                dlg.showModal();
            }
            var stBtn = e.target.closest("[data-status]");
            if (stBtn) {
                var dlgS = document.getElementById("dlg-status");
                if (!dlgS) return;
                var pid = stBtn.dataset.status;
                document.getElementById("status-form").action = "/action/posts/" + pid + "/status";
                document.getElementById("status-post-id").textContent = "#" + pid;
                var sel = dlgS.querySelector("select[name=status]");
                sel.value = stBtn.dataset.statusCurrent || "pending";
                dlgS.showModal();
            }
        });
    }

    /* ---------- Gelbooru bulk ---------- */
    function setupGbBulk() {
        var bar = document.getElementById("gb-bulkbar");
        if (!bar) return;
        function refresh() {
            var sel = document.querySelectorAll(".js-gb:checked");
            bar.hidden = sel.length === 0;
            var c = document.getElementById("gb-bulk-count");
            if (c) c.textContent = String(sel.length);
        }
        document.addEventListener("change", function (e) {
            if (e.target.classList && e.target.classList.contains("js-gb")) refresh();
        });
        refresh();
    }

    /* ---------- Автоотправка форм фильтров ---------- */
    function setupAutosubmit() {
        document.querySelectorAll("[data-autosubmit]").forEach(function (el) {
            if (el.tagName === "FORM") {
                el.addEventListener("change", function (e) {
                    if (e.target.dataset.autosubmit !== undefined || e.target.type === "checkbox" || e.target.tagName === "SELECT") {
                        el.submit();
                    }
                });
            } else {
                el.addEventListener("change", function () {
                    var f = el.closest("form");
                    if (f) f.submit();
                });
            }
        });
    }

    /* ---------- Мобильный сайдбар ---------- */
    function setupSidebar() {
        var burger = document.getElementById("burger");
        var backdrop = document.getElementById("sidebar-backdrop");
        if (burger) burger.addEventListener("click", function () {
            document.body.classList.toggle("nav-open");
        });
        if (backdrop) backdrop.addEventListener("click", function () {
            document.body.classList.remove("nav-open");
        });
    }

    /* ---------- Ссылка на старый интерфейс ---------- */
    function setupOldLink() {
        var a = document.getElementById("old-ui-link");
        if (a) a.href = window.location.protocol + "//" + window.location.hostname + ":8000/";
    }

    /* ---------- Поллинг ---------- */
    async function fetchJson(url) {
        try {
            var r = await fetch(url);
            if (r.ok) return await r.json();
        } catch (e) { /* сеть */ }
        return null;
    }

    function statPath(el) {
        var key = el.dataset.stat;
        if (!key) return null;
        var cur = null;
        return function (data) {
            cur = data;
            var val = key.split(".").reduce(function (o, k) { return o ? o[k] : undefined; }, data);
            if (val !== undefined && val !== null) el.textContent = String(val);
        };
    }

    function setupPolling() {
        /* воркер-индикатор в сайдбаре — на всех страницах */
        var dot = document.getElementById("worker-dot");
        var label = document.getElementById("worker-label");
        async function pollWorker() {
            var d = await fetchJson("/api/stats");
            if (!d || !d.worker) return;
            var st = d.worker.status === "ok" ? "ok" : "unreachable";
            if (dot) dot.dataset.state = st;
            if (label) label.textContent = st === "ok" ? "бот работает" : "бот недоступен";
            /* заодно обновим числа на дашборде, если они есть */
            if (d.stats) {
                document.querySelectorAll("[data-stat]").forEach(function (el) {
                    var fn = statPath(el);
                    if (fn) fn({ stats: d.stats });
                });
            }
            var tq = d.task_queue;
            var tqEl = document.getElementById("dash-tq");
            if (tq && tqEl) {
                tqEl.textContent = (tq.queued || 0) + " в очереди · " + (tq.in_progress || 0) + " выполняется · " + (tq.error || 0) + " ошибок";
            }
            var wEl = document.getElementById("dash-worker");
            if (wEl && d.worker) {
                var ok = d.worker.status === "ok";
                wEl.dataset.state = ok ? "ok" : "warn";
                wEl.textContent = ok ? "работает" : "недоступен";
            }
        }
        if (dot) { pollWorker(); setInterval(pollWorker, 15000); }

        /* прогресс обработки — страница списка */
        var page = document.querySelector("[data-poll=processing]");
        if (page) {
            async function pollProgress() {
                var d = await fetchJson("/api/processing/progress");
                if (!d || !d.items) return;
                d.items.forEach(function (it) {
                    var row = document.querySelector('[data-prow="' + it.post_id + '"]');
                    if (!row) return;
                    var prog = row.querySelector(".progress");
                    if (prog) prog.hidden = false;
                    var bar = row.querySelector(".progress-bar");
                    var label2 = row.querySelector(".progress-label");
                    if (bar) bar.style.width = Math.min(100, it.percent || 0) + "%";
                    if (label2) {
                        label2.textContent = Math.round(it.percent || 0) + "%"
                            + (it.frame && it.total_frames ? " (" + it.frame + "/" + it.total_frames + ")" : "");
                    }
                    var badge = row.querySelector(".badge");
                    if (badge && !badge.classList.contains("pst-processing")) {
                        badge.className = "badge pst-processing";
                        badge.textContent = "Обрабатывается";
                    }
                });
            }
            pollProgress();
            setInterval(pollProgress, 2000);
        }
    }

    /* ---------- Init ---------- */
    document.addEventListener("DOMContentLoaded", function () {
        urlToast();
        setupConfirm();
        setupMenus();
        setupDialogs();
        setupBulk();
        setupPostDialogs();
        setupGbBulk();
        setupAutosubmit();
        setupSidebar();
        setupOldLink();
        setupPolling();
    });
})();
