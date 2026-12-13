"""Проверка синтаксиса инлайн-JS из отрендеренных страниц (node --check).

Регрессионная защита: синтаксическая ошибка в инлайн-скрипте шаблона
(например, незакрытая скобка после правки) роняет ВСЮ клиентскую логику
страницы — чекбоксы, массовую отправку, пагинацию. Unit-тесты рендеринга
такое не ловят: Jinja отрендерит любой текст в <script>.
Пропускается, если node недоступен (например, в CI).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile


def test_inline_js_syntax(tmp_path):
    node = shutil.which("node")
    if node is None:
        import pytest

        pytest.skip("node недоступен — проверка синтаксиса JS пропущена")

    from conftest import run_with_db

    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web.router import router

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            # tab=subs/blacklist инлайн-скриптов не имеют (блок только для new)
            for url, required in (
                ("/gelbooru?tab=new", True),
                ("/gelbooru?tab=subs", False),
                ("/local_files", True),
            ):
                r = client.get(url)
                assert r.status_code == 200, f"{url}: {r.status_code}"
                scripts = re.findall(r"<script>(.*?)</script>", r.text, re.S)
                if required:
                    assert scripts, f"{url}: инлайн-скриптов нет"
                if not scripts:
                    continue
                for i, js in enumerate(scripts):
                    f = tempfile.NamedTemporaryFile(
                        "w", suffix=".js", delete=False, encoding="utf-8"
                    )
                    f.write(js)
                    f.close()
                    p = subprocess.run(
                        [node, "--check", f.name], capture_output=True, text=True
                    )
                    assert p.returncode == 0, (
                        f"{url} script[{i}]: синтаксическая ошибка JS:\n{p.stderr[:1000]}"
                    )

    run_with_db(tmp_path, body)
