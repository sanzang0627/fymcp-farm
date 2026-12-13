#!/usr/bin/env python3
"""改完 flow.html 后，把最新页面重新内嵌进 webapp.py。

平时不用管：webapp.py 会优先读同目录的 flow.html。
只有当你把 webapp.py 单独拷到别处（没有 flow.html）时，内嵌副本才生效。

用法：  ./.venv/bin/python build_embed.py
"""
from pathlib import Path

HERE = Path(__file__).parent
py_path = HERE / "webapp.py"
html_path = HERE / "flow.html"

html = html_path.read_text(encoding="utf-8")
if '"""' in html:
    raise SystemExit("flow.html 里出现三引号，无法安全内嵌")

src = py_path.read_text(encoding="utf-8")
marker = "def main() -> None:"
block = ('\n# ==== 内嵌页面（由 flow.html 自动生成，改样式请改 flow.html 后重跑 build_embed.py）====\n'
         'PAGE = r"""' + html + '"""\n\n')

if "# ==== 内嵌页面" in src:
    start = src.index("# ==== 内嵌页面")
    end = src.index(marker)
    src = src[:start] + block.lstrip("\n") + src[end:]
else:
    src = src.replace(marker, block.lstrip("\n") + marker, 1)

py_path.write_text(src, encoding="utf-8")
print(f"已更新内嵌页面：{len(html)} 字符 → webapp.py")
