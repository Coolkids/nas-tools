"""校验发布使用的后端版本号与锁文件。"""
import ast
from pathlib import Path
import re
import sys
import tomllib

root = Path(__file__).resolve().parents[2]
source = ast.parse((root / "version.py").read_text(encoding="utf-8"))
tag, = (ast.literal_eval(node.value) for node in source.body if isinstance(node, ast.Assign)
        and any(isinstance(name, ast.Name) and name.id == "APP_VERSION" for name in node.targets))
project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
locked, = (item["version"] for item in lock["package"] if item["name"] == project["name"])
if not isinstance(tag, str) or not re.fullmatch(r"v4\.(0|[1-9]\d*)\.(0|[1-9]\d*)", tag):
    raise SystemExit("发布版本必须为 v4.x.x")
if tag[1:] != project["version"] or tag[1:] != locked:
    raise SystemExit("version.py、pyproject.toml 和 uv.lock 版本不一致")
print(tag if "--tag" in sys.argv else f"version={tag}")
