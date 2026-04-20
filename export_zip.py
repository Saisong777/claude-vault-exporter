"""claude-vault-exporter · Phase 1
官方 ZIP（Settings→Privacy→Export data）→ Obsidian markdown

用法：
  python export_zip_to_vault.py ~/Downloads/data-export-*.zip
  python export_zip_to_vault.py --dry-run ~/Downloads/data-export-*.zip

結構：
  $VAULT_PATH/$CLAUDE_ARCHIVE_SUBPATH/
    ├── .sync-state.json          # 增量同步狀態
    ├── index.md                   # Dataview 總表
    ├── _backup/                   # 原始 JSON 冷儲存
    │   └── conversations-YYYY-MM-DD.json
    ├── chats/                     # 所有對話（按日期 flat）
    │   └── YYYY-MM-DD_title_abc123.md
    └── projects/                  # Project 分組（若有）
        └── <project-slug>/
            └── YYYY-MM-DD_xxx.md

頻道：
  - 第一次跑：全量，約每 100 對話 1-2 秒
  - 之後重跑：用 sync-state.json diff，只處理變動
"""
from __future__ import annotations
import argparse
import json
import os
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_VAULT = Path.home() / "Obsidian" / "Vault"
VAULT = Path(os.environ.get("VAULT_PATH", str(DEFAULT_VAULT))).expanduser()
OUT_SUB = os.environ.get("CLAUDE_ARCHIVE_SUBPATH", "Claude Archive")
OUT = VAULT / OUT_SUB
STATE_FP = OUT / ".sync-state.json"
BACKUP_DIR = OUT / "_backup"


def _safe_slug(text: str, maxlen: int = 50) -> str:
    """檔名安全化。保留中文、英文、數字、底線、連字號。"""
    s = re.sub(r"[\\/:*?\"<>|#^\[\]\n\r]", "_", text or "")
    s = re.sub(r"\s+", "_", s).strip("_")
    # 去掉多餘 underscore
    s = re.sub(r"_+", "_", s)
    return s[:maxlen] or "untitled"


def _load_state() -> dict:
    if STATE_FP.exists():
        try:
            return json.loads(STATE_FP.read_text())
        except Exception:
            pass
    return {"synced": {}, "last_run": None}


def _save_state(s: dict) -> None:
    STATE_FP.parent.mkdir(parents=True, exist_ok=True)
    STATE_FP.write_text(json.dumps(s, ensure_ascii=False, indent=2))


def _extract_from_zip(zip_path: Path) -> dict:
    """從官方 export ZIP 讀出 conversations + projects + memories。
    回 dict: {conversations: [...], projects: [...], memories: [...]}"""
    out: dict[str, Any] = {"conversations": [], "projects": [], "memories": []}
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        for key, fname in [
            ("conversations", "conversations.json"),
            ("projects", "projects.json"),
            ("memories", "memories.json"),
        ]:
            candidates = [n for n in names if n.endswith(fname) and not n.startswith("__MACOSX")]
            if not candidates:
                continue
            path = sorted(candidates, key=len)[0]
            with zf.open(path) as f:
                try:
                    out[key] = json.load(f)
                except Exception as e:
                    print(f"  ! {fname} 解析失敗：{e}", file=sys.stderr)
    return out


def _extract_artifacts(text: str) -> list[dict]:
    """從 message text 抽 <antArtifact> tags 當獨立 artifact。"""
    artifacts = []
    pattern = re.compile(
        r'<antArtifact[^>]*identifier="([^"]+)"[^>]*type="([^"]+)"[^>]*?(?:language="([^"]+)")?[^>]*?title="([^"]*)"[^>]*>(.*?)</antArtifact>',
        re.DOTALL,
    )
    for m in pattern.finditer(text or ""):
        artifacts.append({
            "id": m.group(1),
            "type": m.group(2),
            "language": m.group(3) or "",
            "title": m.group(4),
            "content": m.group(5),
        })
    return artifacts


def _chat_to_md(chat: dict) -> tuple[str, str]:
    """轉一個對話成 markdown。回 (filename, content)。"""
    uuid = chat.get("uuid", "")
    title = chat.get("name") or "untitled"
    created = chat.get("created_at", "")
    date_prefix = created[:10] if created else "0000-00-00"
    updated = chat.get("updated_at", created)
    model = chat.get("model", "")
    project = chat.get("project", {}) or {}
    project_name = project.get("name", "") if isinstance(project, dict) else ""

    fname = f"{date_prefix}_{_safe_slug(title, 40)}_{uuid[:8]}.md"

    # frontmatter
    fm_lines = [
        "---",
        f'title: "{title.replace(chr(34), chr(39))}"',
        "type: claude-chat",
        "source: claude.ai",
        f"claude_uuid: {uuid}",
    ]
    if project_name:
        fm_lines.append(f'claude_project: "{project_name.replace(chr(34), chr(39))}"')
    fm_lines += [
        f"model: {model}",
        f"created_at: {created[:19]}" if created else "created_at: ",
        f"updated_at: {updated[:19]}" if updated else "updated_at: ",
        "tags:",
        "  - source/claude",
        "  - type/claude-chat",
    ]
    if project_name:
        fm_lines.append(f"  - project/{_safe_slug(project_name, 30)}")
    fm_lines.append("---")

    # body
    body_lines = [f"\n# {title}\n"]
    all_artifacts: list[dict] = []
    for msg in chat.get("chat_messages", []):
        sender = msg.get("sender", "?")
        text = msg.get("text", "") or ""
        ts = msg.get("created_at", "")[:19]
        role_icon = "👤 **Sai**" if sender == "human" else "🤖 **Claude**"
        body_lines.append(f"\n## {role_icon}  <sub>{ts}</sub>\n")
        # 抽 artifacts 獨立列出
        arts = _extract_artifacts(text)
        if arts:
            for a in arts:
                body_lines.append(
                    f"\n**📦 Artifact**: `{a['title']}` _({a['type']}"
                    + (f" · {a['language']}" if a['language'] else "") + ")_\n"
                )
                lang = a.get("language") or ""
                body_lines.append(f"```{lang}\n{a['content']}\n```\n")
            # 把 antArtifact tag 從 text 移除
            text_clean = re.sub(
                r"<antArtifact[^>]*>.*?</antArtifact>",
                "_(artifact 已抽到獨立 code block)_", text, flags=re.DOTALL,
            )
            body_lines.append(text_clean)
            all_artifacts.extend(arts)
        else:
            body_lines.append(text)

    if all_artifacts:
        body_lines.append(f"\n\n---\n\n_共 {len(all_artifacts)} 個 artifact，已獨立擷取_\n")

    content = "\n".join(fm_lines) + "\n".join(body_lines)
    return fname, content


def _write_chat(chat: dict, by_project: bool = True) -> tuple[Path, bool]:
    """寫入 vault。回 (path, is_new_or_updated)。"""
    fname, content = _chat_to_md(chat)

    project = chat.get("project") or {}
    project_name = project.get("name", "") if isinstance(project, dict) else ""

    # 主要存放：若有 project 放 projects/，否則 chats/
    if by_project and project_name:
        target_dir = OUT / "projects" / _safe_slug(project_name, 40)
    else:
        target_dir = OUT / "chats"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / fname

    # 檢查是否已存在且內容沒變
    if target.exists() and target.read_text(encoding="utf-8", errors="ignore") == content:
        return target, False

    target.write_text(content, encoding="utf-8")
    return target, True


def _write_projects(projects: list[dict]) -> int:
    """每個 Project 寫一個 md（含 custom instructions + knowledge files metadata）。"""
    if not projects:
        return 0
    pdir = OUT / "_projects"
    pdir.mkdir(parents=True, exist_ok=True)
    n = 0
    for p in projects:
        uuid = p.get("uuid", "")
        name = (p.get("name") or "untitled").strip()
        created = (p.get("created_at") or "")[:10]
        updated = (p.get("updated_at") or "")[:10]
        description = p.get("description", "")
        prompt = p.get("prompt_template", "")
        is_private = p.get("is_private", True)
        docs = p.get("docs", []) or []
        creator = (p.get("creator") or {}).get("full_name", "")

        fm = [
            "---",
            f'title: "{name.replace(chr(34), chr(39))}"',
            "type: claude-project",
            "source: claude.ai",
            f"claude_project_uuid: {uuid}",
            f"created_at: {created}",
            f"updated_at: {updated}",
            f"is_private: {is_private}",
            "tags:",
            "  - source/claude",
            "  - type/claude-project",
            "---",
            "",
            f"# 📦 Project: {name}",
            "",
        ]
        body = []
        if description:
            body.append(f"## 📝 描述\n\n{description}\n")
        if prompt:
            body.append(f"## 🧠 Custom Instructions（Project 人格）\n\n```\n{prompt}\n```\n")
        if docs:
            body.append(f"## 📄 Knowledge Files ({len(docs)})\n")
            for d in docs:
                fn = d.get("file_name") or d.get("name", "?")
                body.append(f"- `{fn}`")
            body.append("")
        body.append(f"\n_creator: {creator} · created: {created} · updated: {updated}_\n")

        fname = f"{created}_{_safe_slug(name, 40)}_{uuid[:8]}.md"
        (pdir / fname).write_text("\n".join(fm) + "\n".join(body), encoding="utf-8")
        n += 1
    return n


def _write_memories(memories: list[dict]) -> int:
    """處理 memories.json（Claude 的 long-term memory）。"""
    if not memories:
        return 0
    mdir = OUT / "_memories"
    mdir.mkdir(parents=True, exist_ok=True)
    for mem in memories:
        main_text = mem.get("conversations_memory", "")
        proj_mems = mem.get("project_memories", {}) or {}
        updated = datetime.now().strftime("%Y-%m-%d")

        # Main memory
        if main_text:
            fm = [
                "---",
                'title: "Claude Conversations Memory（整體長期記憶）"',
                "type: claude-memory",
                "source: claude.ai",
                f"exported_at: {updated}",
                "tags:",
                "  - source/claude",
                "  - type/claude-memory",
                "---",
                "",
                "# 🧠 Claude Conversations Memory",
                "",
                "_這是 Claude.ai 累積的關於 Sai 的長期記憶（跨 Project）。可餵回 Claude Code 當 context。_",
                "",
                "---",
                "",
                main_text,
            ]
            (mdir / "conversations_memory.md").write_text("\n".join(fm), encoding="utf-8")

        # Per-project memories
        for proj_uuid, proj_text in proj_mems.items():
            if not proj_text:
                continue
            fm = [
                "---",
                f'title: "Project Memory {proj_uuid[:8]}"',
                "type: claude-memory/project",
                f"claude_project_uuid: {proj_uuid}",
                f"exported_at: {updated}",
                "tags:",
                "  - source/claude",
                "  - type/claude-memory",
                "---",
                "",
                f"# 🧠 Project Memory — {proj_uuid[:8]}",
                "",
                "",
                proj_text,
            ]
            (mdir / f"project_memory_{proj_uuid[:8]}.md").write_text("\n".join(fm), encoding="utf-8")
    return sum(1 for m in memories if m.get("conversations_memory")) + sum(
        len(m.get("project_memories", {}) or {}) for m in memories
    )


def _build_index(all_chats: list[dict]) -> None:
    """建 index.md（Dataview friendly）。"""
    by_project: dict[str, list[dict]] = {}
    no_project: list[dict] = []
    for c in all_chats:
        p = c.get("project") or {}
        pn = p.get("name", "") if isinstance(p, dict) else ""
        if pn:
            by_project.setdefault(pn, []).append(c)
        else:
            no_project.append(c)

    total = len(all_chats)
    idx = [
        "---",
        'title: "Claude Archive — Index"',
        "type: claude-archive-index",
        f"updated: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "tags:",
        "  - source/claude",
        "---",
        "",
        f"# 🤖 Claude Archive",
        "",
        f"共 **{total}** 個對話 · {len(by_project)} 個 Project · 最後更新 {datetime.now().strftime('%Y-%m-%d')}",
        "",
        "## 📦 Projects",
        "",
    ]
    for name in sorted(by_project.keys()):
        chats = sorted(by_project[name], key=lambda c: c.get("created_at", ""), reverse=True)
        idx.append(f"### {name}  ({len(chats)})")
        idx.append("")
        for c in chats[:10]:
            date = c.get("created_at", "")[:10]
            title = c.get("name", "untitled")
            idx.append(f"- `{date}` {title}")
        if len(chats) > 10:
            idx.append(f"- _...還有 {len(chats)-10} 個_")
        idx.append("")

    idx.append("## 🗂 無 Project 的對話")
    idx.append("")
    recent = sorted(no_project, key=lambda c: c.get("created_at", ""), reverse=True)[:20]
    for c in recent:
        date = c.get("created_at", "")[:10]
        title = c.get("name", "untitled")
        idx.append(f"- `{date}` {title}")
    if len(no_project) > 20:
        idx.append(f"- _...還有 {len(no_project)-20} 個_")

    (OUT / "index.md").write_text("\n".join(idx), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("zip", type=Path, help="官方 export ZIP 路徑")
    ap.add_argument("--dry-run", action="store_true", help="只預覽，不寫檔")
    ap.add_argument("--no-index", action="store_true", help="不重建 index.md")
    ap.add_argument("--no-hook", "--no-rag-trigger", dest="no_hook", action="store_true",
                    help="不觸發 POST_SYNC_HOOK")
    args = ap.parse_args()

    if not args.zip.exists():
        print(f"✗ ZIP 不存在：{args.zip}")
        return 1

    # 1. 解 ZIP 取 conversations + projects + memories
    print(f"📦 解析 {args.zip.name}...")
    try:
        bundle = _extract_from_zip(args.zip)
    except Exception as e:
        print(f"✗ 解析失敗：{e}")
        return 2

    conversations = bundle["conversations"]
    projects_data = bundle["projects"]
    memories_data = bundle["memories"]

    print(f"✓ 對話：{len(conversations)}  ·  Projects：{len(projects_data)}  ·  Memories：{len(memories_data)}")

    if args.dry_run:
        print("\n=== Projects ===")
        for p in projects_data:
            docs_n = len(p.get("docs", []) or [])
            has_prompt = "✓" if p.get("prompt_template") else "·"
            print(f"  [{has_prompt}] {p.get('name', '')[:40]:40s} (docs: {docs_n})")
        print(f"\n=== Conversations ===")
        print(f"  total: {len(conversations)}")
        print(f"  (note: Anthropic 官方 export **不含** conversation→project 連結)")
        return 0

    # 2. 備份原始 ZIP（冷儲存）
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup_name = f"conversations-{datetime.now().strftime('%Y-%m-%d-%H%M')}.json"
    (BACKUP_DIR / backup_name).write_text(
        json.dumps(conversations, ensure_ascii=False, indent=2),
    )
    print(f"✓ 冷備份：{(BACKUP_DIR / backup_name).relative_to(VAULT)}")

    # 3. 增量寫入
    state = _load_state()
    new_n = 0
    updated_n = 0
    skipped_n = 0

    for c in conversations:
        uuid = c.get("uuid", "")
        updated = c.get("updated_at", c.get("created_at", ""))
        if uuid and state["synced"].get(uuid) == updated:
            skipped_n += 1
            continue
        try:
            target, changed = _write_chat(c)
            if changed:
                if uuid in state["synced"]:
                    updated_n += 1
                else:
                    new_n += 1
            state["synced"][uuid] = updated
        except Exception as e:
            print(f"  ✗ {c.get('name', '?')}: {e}")

    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    _save_state(state)

    # 4a. 寫 Projects
    proj_n = _write_projects(projects_data)
    if proj_n:
        print(f"✓ 寫 {proj_n} 個 Project（含 custom instructions）→ _projects/")

    # 4b. 寫 Memories
    mem_n = _write_memories(memories_data)
    if mem_n:
        print(f"✓ 寫 {mem_n} 個 Memory → _memories/")

    # 4c. 重建 index
    if not args.no_index:
        _build_index(conversations)
        print(f"✓ index.md 更新")

    # 5. 觸發 post-export hook（給有接 indexer / RAG 的人用）
    #    設 POST_SYNC_HOOK=/path/to/script.sh 即會在 export 完成後執行
    if not args.no_hook:
        post_hook = os.environ.get("POST_SYNC_HOOK", "").strip()
        if post_hook:
            import subprocess
            hook_path = Path(post_hook).expanduser()
            if hook_path.exists():
                subprocess.Popen([str(hook_path)], start_new_session=True)
                print(f"✓ post-export hook triggered: {hook_path.name}")

    # 6. 總結
    print()
    print("=" * 50)
    print(f"新增：{new_n}")
    print(f"更新：{updated_n}")
    print(f"略過（沒變動）：{skipped_n}")
    print(f"總對話：{len(conversations)}")
    print()
    print(f"📂 位置：{OUT.relative_to(VAULT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
