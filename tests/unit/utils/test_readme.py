# SPDX-License-Identifier: Apache-2.0

import pytest
import readme_renderer.rst

from warehouse.utils import readme


def test_render_with_none():
    result = readme.render(None)
    assert result is None


@pytest.mark.parametrize(
    "content_type", [None, "", "text/x-rst", "text/x-rst; charset=UTF-8", "TEXT/X-RST"]
)
@pytest.mark.parametrize("use_fallback", [True, False])
def test_rst_rendering_disabled(content_type, use_fallback, mocker):
    rst_render = mocker.patch.object(readme_renderer.rst, "render")
    value = (
        "Title\n=====\n\n**bold** <script>alert('x')</script>\n.. invalid-directive::"
    )

    result = readme.render(value, content_type, use_fallback=use_fallback)

    assert result == (
        "<pre>Title<br>=====<br><br>**bold** &lt;script&gt;alert('x')&lt;/script&gt;"
        "<br>.. invalid-directive::</pre>"
    )
    rst_render.assert_not_called()


def test_can_render_plaintext():
    result = readme.render("raw thing", "text/plain")
    assert result == "<pre>raw thing</pre>"


def test_can_render_markdown():
    result = readme.render("raw thing", "text/markdown")
    assert result == "<p>raw thing</p>\n"


@pytest.mark.parametrize("use_fallback", [True, False])
def test_failed_render_fallback(use_fallback, mocker):
    mocker.patch.object(readme_renderer.markdown, "render", return_value=None)

    result = readme.render("<raw thing>", "text/markdown", use_fallback=use_fallback)

    assert result == ("&lt;raw thing&gt;" if use_fallback else None)


def test_can_render_missing_content_type():
    result = readme.render("raw thing")
    assert result == "<pre>raw thing</pre>"


def test_can_render_blank_content_type():
    result = readme.render("wild thing", "")
    assert result == "<pre>wild thing</pre>"


def test_renderer_version():
    assert readme.renderer_version() is not None
