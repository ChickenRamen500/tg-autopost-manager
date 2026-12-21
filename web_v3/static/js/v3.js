// v3.js — минимальный JavaScript для тостов и форм

// Автоматическое скрытие тостов через 5 секунд
document.addEventListener("DOMContentLoaded", function() {
    const toasts = document.querySelectorAll(".toast");
    toasts.forEach(function(toast) {
        setTimeout(function() {
            toast.remove();
        }, 5000);
    });
});

// Подтверждение удаления
document.addEventListener("click", function(e) {
    if (e.target.dataset.confirm) {
        if (!confirm(e.target.dataset.confirm)) {
            e.preventDefault();
        }
    }
});

// Автоотправка форм при изменении select
document.addEventListener("change", function(e) {
    if (e.target.matches("select[data-auto-submit]")) {
        e.target.form.submit();
    }
});
