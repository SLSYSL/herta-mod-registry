"""herta-mod-registry 发布脚本。

交互式发布一个 Mod:
  1. 询问 id / org / client / author / title / version / date / description / note
  2. 让用户选择 {id}.zip 文件，自动计算 SHA-256
  3. 把条目写入 index.json
  4. 提交、创建标签 {org}/{client}/{id}/v{version}，并把分支和标签全部推送
  5. 调用 gh-cli 创建 Release: 标题={title} v{version}，正文=# {description}\\n\\n{note}，并上传 zip 资产

用法:
  python publish.py            # 正式发布
  python publish.py --dry-run  # 只预览，不写 index.json、不执行 git/gh
  python publish.py --sync-release <org>/<client>/<id>
                               # 把 index.json 里的 title/description/note 重新派生到该 Mod 的所有 Release
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent
INDEX = REPO / "index.json"

try:  # 让中文在重定向/部分终端下也能正常输出
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


# ---------- 交互输入 ----------


def ask_required(name: str) -> str:
    while True:
        value = input(f"{name}: ").strip()
        if value:
            return value
        print("  ✗ 不能为空，请重新输入。")


def ask_tag_segment(name: str) -> str:
    """该字段会拼进 git tag 名称 {org}/{client}/{id}/v{version}，必须是 tag 安全字符。"""
    while True:
        value = ask_required(name)
        if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
            print("  ✗ 只能包含字母、数字、点、下划线、连字符。")
            continue
        if ".." in value or value.endswith(".") or value.endswith(".lock"):
            print("  ✗ 不能包含连续的点，且不能以 . 或 .lock 结尾。")
            continue
        return value


def ask_date() -> str:
    today = date.today().isoformat()
    while True:
        raw = input(f"date (YYYY-MM-DD，回车默认 {today}): ").strip() or today
        try:
            date.fromisoformat(raw)
            return raw
        except ValueError:
            print("  ✗ 日期格式不对，示例: 2026-01-31")


def ask_multiline(name: str) -> str:
    print(f"{name} (可多行；输完后单独一行输入 EOF 结束，Windows 也可按 Ctrl+Z 回车):")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:  # Windows: Ctrl+Z 回车
            break
        if line.strip() == "EOF":
            break
        lines.append(line)
    return "\n".join(lines).strip()


def pick_zip_dialog(mod_id: str) -> Path | None:
    """直接回车时弹出的文件选择框（无图形环境则返回 None）。"""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception:
        return None
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askopenfilename(
        title=f"选择 {mod_id}.zip",
        filetypes=[("ZIP 压缩包", "*.zip"), ("所有文件", "*.*")],
    )
    root.destroy()
    return Path(chosen) if chosen else None


def ask_zip(mod_id: str) -> Path:
    print(f"请提供 {mod_id}.zip 的路径（可直接把文件拖进本窗口后回车，或直接回车弹出选择框）:")
    while True:
        raw = input(f"{mod_id}.zip 路径: ").strip().strip('"').strip("'")
        if not raw:
            picked = pick_zip_dialog(mod_id)
            if picked is None:
                continue
            path = picked
        else:
            path = Path(raw).expanduser()
        if not path.is_file():
            print("  ✗ 文件不存在，请重新输入。")
            continue
        if path.name.lower() != f"{mod_id}.zip".lower():
            if input(f"  ⚠ 文件名是 {path.name} 而非 {mod_id}.zip，仍要继续? (y/N) ").strip().lower() != "y":
                continue
        return path


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def confirm(question: str) -> bool:
    return input(f"{question} (y/N): ").strip().lower() == "y"


# ---------- git ----------


def git(*args: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["git", *args], cwd=REPO, capture_output=capture, text=capture,
            encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        sys.exit("✗ 未找到 git 命令，请先安装 git。")
    if check and result.returncode != 0:
        sys.exit(f"✗ git 命令失败: git {' '.join(args)}")
    return result


# ---------- 主流程 ----------


def sync_release(mod_path: str, dry_run: bool = False) -> None:
    """以 index.json 为唯一事实源，刷新该 Mod 全部 Release 的标题与正文。"""
    parts = mod_path.split("/")
    if len(parts) != 3:
        sys.exit("用法: --sync-release <org>/<client>/<id>")
    org, client, mod_id = parts
    with open(INDEX, encoding="utf-8") as f:
        data = json.load(f)
    entry = next(
        (m for m in data["mods"] if m.get("org") == org and m.get("client") == client and m.get("id") == mod_id),
        None,
    )
    if entry is None:
        sys.exit(f"✗ index.json 里没有 {org}/{client}/{mod_id}")
    versions = list((entry.get("versions") or {}).keys())
    if not versions:
        sys.exit("该条目没有任何版本。")
    notes = f"# {entry.get('description', '')}\n\n{entry.get('note', '')}".strip()
    print("将写入的 Release 正文:")
    print(notes)
    print()
    print("将同步的 Release:")
    for v in versions:
        print(f"    {org}/{client}/{mod_id}/v{v}")
    if dry_run:
        print("[dry-run] 未执行任何修改。")
        return
    if not confirm("确认同步? "):
        sys.exit("已取消。")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tf:
        tf.write(notes)
        notes_file = tf.name
    try:
        for v in versions:
            tag = f"{org}/{client}/{mod_id}/v{v}"
            title = f"{entry.get('title', '')} v{v}"
            result = subprocess.run(
                ["gh", "release", "edit", tag, "--title", title, "--notes-file", notes_file],
                cwd=REPO,
            )
            if result.returncode != 0:
                print(f"⚠ {tag} 同步失败（Release 可能不存在），已跳过。")
            else:
                print(f"✓ 已同步 {tag}")
    finally:
        os.unlink(notes_file)


def main() -> None:
    parser = argparse.ArgumentParser(description="发布 Mod 到 herta-mod-registry")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不写 index.json、不执行 git/gh")
    parser.add_argument("--sync-release", metavar="<org>/<client>/<id>", help="把 index.json 的 title/description/note 同步到该 Mod 的所有 Release")
    args = parser.parse_args()

    if shutil.which("gh") is None:
        sys.exit("✗ 未找到 gh 命令，请先安装 GitHub CLI 并执行 gh auth login。")
    if not (REPO / ".git").exists():
        sys.exit(f"✗ {REPO} 不是 git 仓库。")

    if args.sync_release:
        sync_release(args.sync_release, dry_run=args.dry_run)
        return

    print("=" * 52)
    print(" herta-mod-registry 发布脚本")
    print("=" * 52)

    mod_id = ask_tag_segment("id")
    org = ask_tag_segment("org")
    client = ask_tag_segment("client")
    author = ask_required("author")
    title = ask_required("title")
    version = ask_tag_segment("version")
    date_str = ask_date()
    description = ask_multiline("description")
    note = ask_multiline("note")

    zip_path = ask_zip(mod_id)
    print("正在计算 SHA-256 ...")
    sha256 = sha256_of(zip_path)

    tag = f"{org}/{client}/{mod_id}/v{version}"
    # 正文格式: # {description}\n\n{note}；description 为空时不输出空标题
    heading = f"# {description}" if description else ""
    notes = f"{heading}\n\n{note}".strip()

    # ---- 组装 index.json ----
    if INDEX.exists():
        try:
            with open(INDEX, encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError as exc:
            sys.exit(f"✗ index.json 不是合法 JSON，请先修复: {exc}")
    else:
        data = {}
    data.setdefault("schema", 1)
    data.setdefault("mods", [])
    if not isinstance(data["mods"], list):
        sys.exit("✗ index.json 的 mods 不是数组，请人工检查。")

    entry = {
        "id": mod_id,
        "org": org,
        "client": client,
        "author": author,
        "title": title,
        "date": date_str,
        "description": description,
        "note": note,
        "versions": {},
    }
    same_id = [m for m in data["mods"] if m.get("id") == mod_id]
    existing = next(
        (m for m in same_id if m.get("org") == org and m.get("client") == client), None
    )
    if existing is None:
        if same_id:
            print(f"⚠ 其他 org/client 下已存在 id={mod_id} 的条目（tag 命名空间不同，互不覆盖）:")
            for m in same_id:
                print(f"    {m.get('org')}/{m.get('client')}/{m.get('id')} — {m.get('title')}")
            if not confirm("仍要作为新条目继续吗? "):
                sys.exit("已取消。若是同一个 mod 发新版，请核对 org/client；若是不同 mod，请换一个 id。")
        entry["versions"][version] = sha256
        data["mods"].append(entry)
        action = "新增"
    else:
        print(f"已存在条目 {org}/{client}/{mod_id}:")
        print(f"    title : {existing.get('title')}")
        print(f"    author: {existing.get('author')}")
        print(f"    已有版本: {', '.join(existing.get('versions') or {}) or '（无）'}")
        if not confirm(f"这次发布的是同一个 mod 的 v{version} 吗? "):
            sys.exit("已取消。若是不同的 mod，请换一个 id。")
        versions = dict(existing.get("versions") or {})
        if version in versions and versions[version] != sha256:
            if not confirm(f"⚠ 版本 {version} 已存在且 SHA-256 不同，要覆盖吗? "):
                sys.exit("已取消。")
        versions[version] = sha256
        entry["versions"] = versions
        # 以固定字段顺序重建，并保留条目里可能存在的其他自定义字段
        merged = {}
        for key in ("id", "org", "client", "author", "title", "date", "description", "note", "versions"):
            merged[key] = entry[key]
        for key, value in existing.items():
            if key not in merged:
                merged[key] = value
        data["mods"][data["mods"].index(existing)] = merged
        action = "更新"

    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    if git("rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False).returncode == 0:
        sys.exit(f"✗ 本地已存在标签 {tag}，请更换版本号或先删除旧标签。")

    # ---- 预览确认 ----
    print()
    print("-" * 52)
    print(f"zip        : {zip_path}")
    print(f"SHA-256    : {sha256}")
    print(f"index.json : {action}条目 {org}/{client}/{mod_id}")
    print(f"标签       : {tag}")
    print(f"Release    : {title} v{version}")
    print(f"Release 说明:\n{notes}\n")
    if not notes:
        print("⚠ Release 说明为空。")
    print("将写入的条目:")
    print(json.dumps(entry, ensure_ascii=False, indent=2))
    print("-" * 52)

    if args.dry_run:
        print("[dry-run] 以上为预览，未做任何修改。")
        return
    if not confirm("确认发布? "):
        sys.exit("已取消。")

    # ---- 写入 index.json ----
    before = INDEX.read_bytes() if INDEX.exists() else None
    with open(INDEX, "w", encoding="utf-8", newline="\n") as f:
        f.write(payload)
    changed = INDEX.read_bytes() != before
    if changed:
        print("✓ 已更新 index.json")
    else:
        print("· index.json 内容无变化")

    # ---- 提交（可选带上的其他改动）----
    others = []
    for line in git("status", "--porcelain", capture=True).stdout.splitlines():
        path_part = line[3:]
        if "->" in path_part:
            path_part = path_part.split("->", 1)[1].strip()
        if path_part != "index.json":
            others.append(path_part)
    if others:
        print("检测到其他未提交的更改:")
        for p in others:
            print("  ", p)
        if confirm("是否一并提交? "):
            git("add", "-A")

    if changed:
        git("add", "--", "index.json")

    if git("diff", "--cached", "--quiet", check=False).returncode != 0:
        git("commit", "-m", f"Add {org}/{client}/{mod_id} v{version}")
        print("✓ 已提交")
    else:
        print("· 没有需要提交的内容")

    # ---- 标签 + 推送 ----
    git("tag", "-a", tag, "-m", f"{title} v{version}")
    print(f"✓ 已创建标签 {tag}")

    branch = git("rev-parse", "--abbrev-ref", "HEAD", capture=True).stdout.strip()
    if not branch or branch == "HEAD":
        sys.exit("✗ 当前处于 detached HEAD，请先切换到分支再发布。")
    git("push", "origin", branch, f"refs/tags/{tag}")
    print(f"✓ 已推送分支 {branch} 和标签 {tag}")

    # ---- gh 创建 Release 并上传 zip ----
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tf:
        tf.write(notes)
        notes_file = tf.name
    gh_cmd = [
        "gh", "release", "create", tag, str(zip_path),
        "--title", f"{title} v{version}",
        "--notes-file", notes_file,
    ]
    print("+", subprocess.list2cmdline(gh_cmd))
    try:
        result = subprocess.run(gh_cmd, cwd=REPO)
    except FileNotFoundError:
        sys.exit("✗ 未找到 gh 命令。")
    finally:
        os.unlink(notes_file)
    if result.returncode != 0:
        sys.exit("✗ gh release create 失败。标签已推送，可手动重试上面打印的命令。")

    print("\n✓ 发布完成。")


if __name__ == "__main__":
    try:
        main()
    except EOFError:  # 输入流提前结束（如 Ctrl+Z / 管道截断）
        print("\n输入已结束，已取消。")
        sys.exit(130)
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(130)
