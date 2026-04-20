"""把 Claude.ai 的 18 個 Project custom_instructions 轉成 Claude Code skills。

來源：
  ZIP 裡的 projects.json（已被 export_zip_to_vault.py 解到 _projects/）
  或直接從 projects.json 讀

輸出：
  ~/.claude/skills/<slug>/SKILL.md
  每個 skill 是獨立人格，可用 /skill-name 呼叫

用法：
  python projects_to_skills.py <zip-path>
  python projects_to_skills.py --from-vault   # 從 vault/_projects/ 反抽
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

SKILLS_DIR = Path(os.environ.get("SKILLS_DIR", str(Path.home() / ".claude" / "skills"))).expanduser()
DEFAULT_VAULT = Path.home() / "Obsidian" / "Vault"
VAULT = Path(os.environ.get("VAULT_PATH", str(DEFAULT_VAULT))).expanduser()
OUT_SUB = os.environ.get("CLAUDE_ARCHIVE_SUBPATH", "Claude Archive")
PROJECTS_ARCHIVE = VAULT / OUT_SUB / "_projects"
SKILL_PREFIX = os.environ.get("SKILL_PREFIX", "")  # 例如 "dora-" 會變成 dora-<slug>


def _load_name_map() -> dict[str, str]:
    """中文 / 非 ASCII 名 → kebab-case slug 的映射。
    若 $SKILL_NAME_MAP 指向一個 JSON 檔就從那讀；否則空 dict（fallback 到自動 slug）。
    JSON 格式：{"中文名": "english-slug", ...}
    """
    map_path = os.environ.get("SKILL_NAME_MAP")
    if not map_path:
        return {}
    try:
        return json.loads(Path(map_path).expanduser().read_text(encoding="utf-8"))
    except Exception:
        return {}


_NAME_MAP = _load_name_map()


def _slug(name: str, uuid: str = "") -> str:
    """Claude skill name 必須是 kebab-case ASCII。
    優先用手 curate 的映射；fallback 用 uuid 前綴保證唯一。"""
    if name in _NAME_MAP:
        return _NAME_MAP[name]
    ascii_part = re.sub(r"[^a-zA-Z0-9]", "-", name)
    ascii_part = re.sub(r"-+", "-", ascii_part).strip("-").lower()
    ascii_part = ascii_part[:30] if ascii_part else ""
    # 若沒 ascii（純中文）→ 用 uuid 前綴保證唯一
    if not ascii_part and uuid:
        return f"project-{uuid[:8]}"
    # 若 ascii 有但可能重名 → 加 uuid 前綴
    if uuid:
        return f"{ascii_part}-{uuid[:4]}" if ascii_part else f"project-{uuid[:8]}"
    return ascii_part or "project"


def _load_projects_from_zip(zip_path: Path) -> list[dict]:
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.endswith("projects.json")]
        if not names:
            raise FileNotFoundError("projects.json not in ZIP")
        with zf.open(names[0]) as f:
            return json.load(f)


def _load_projects_from_vault() -> list[dict]:
    """從已經匯出的 _projects/ 資料夾反抽（備用路徑）。"""
    out = []
    if not PROJECTS_ARCHIVE.exists():
        return out
    for p in PROJECTS_ARCHIVE.glob("*.md"):
        text = p.read_text(encoding="utf-8")
        # Parse frontmatter + prompt_template
        fm_match = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.DOTALL)
        if not fm_match:
            continue
        fm_text, body = fm_match.groups()
        name_m = re.search(r"title:\s*[\"']?([^\"'\n]+)[\"']?", fm_text)
        uuid_m = re.search(r"claude_project_uuid:\s*(\S+)", fm_text)
        desc_m = re.search(r"##\s*📝\s*描述\s*\n\n(.+?)(?=\n##|\Z)", body, re.DOTALL)
        prompt_m = re.search(r"##\s*🧠\s*Custom Instructions[^\n]*\n\n```\n(.*?)\n```", body, re.DOTALL)
        if not (name_m and prompt_m):
            continue
        out.append({
            "uuid": uuid_m.group(1) if uuid_m else "",
            "name": name_m.group(1).strip(),
            "description": desc_m.group(1).strip() if desc_m else "",
            "prompt_template": prompt_m.group(1).strip(),
        })
    return out


def _write_skill(project: dict) -> Path | None:
    """每個 Project 寫一個 SKILL.md。"""
    name = project.get("name", "").strip()
    prompt = project.get("prompt_template", "").strip()
    description = project.get("description", "").strip()
    uuid = project.get("uuid", "")

    if not prompt:
        return None

    slug = _slug(name, uuid=uuid)
    final_name = f"{SKILL_PREFIX}{slug}"
    skill_dir = SKILLS_DIR / final_name
    skill_dir.mkdir(parents=True, exist_ok=True)

    # Claude Code SKILL.md 標準格式：
    # ---
    # name: my-skill
    # description: when to use this skill
    # ---
    # (content)
    skill_fm = [
        "---",
        f"name: {final_name}",
        f'description: "{(description or name)[:150].replace(chr(34), chr(39))}"',
        f"source: claude.ai project",
        f"claude_project_uuid: {uuid}",
        f"chinese_name: {name}",
        f"migrated_at: {datetime.now().strftime('%Y-%m-%d')}",
        "---",
        "",
        f"# {name}",
        "",
        f"_從 claude.ai Project 「{name}」遷移而來。_",
        "",
    ]
    if description:
        skill_fm.append(f"**描述**：{description}\n")
    skill_fm.append("---\n")
    skill_fm.append("## 人格 / 行為指南\n")
    skill_fm.append(prompt)
    skill_fm.append("")

    skill_path = skill_dir / "SKILL.md"
    skill_path.write_text("\n".join(skill_fm), encoding="utf-8")
    return skill_path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("zip", nargs="?", type=Path, help="官方 export ZIP")
    ap.add_argument("--from-vault", action="store_true",
                    help="從 vault/_projects/ 反抽（不用 ZIP）")
    args = ap.parse_args()

    if args.from_vault or not args.zip:
        projects = _load_projects_from_vault()
        source = "vault/_projects/"
    else:
        projects = _load_projects_from_zip(args.zip)
        source = args.zip.name

    if not projects:
        print(f"✗ 沒讀到 projects（source: {source}）")
        return 1

    print(f"✓ {len(projects)} 個 Projects，從 {source}")
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)

    ok = skipped = 0
    for p in projects:
        result = _write_skill(p)
        if result:
            ok += 1
            name = p.get("name", "?")
            print(f"  ✓ {name[:40]:<40} → {result.relative_to(Path.home())}")
        else:
            skipped += 1
            print(f"  · {p.get('name', '?')[:40]:<40} (沒 prompt_template，跳)")

    print(f"\n完成：寫 {ok} 個 skills，跳過 {skipped} 個")
    print(f"\n使用方式：")
    print(f"  在 Claude Code / Claude Desktop：打 / 然後選 skill")
    print(f"  Skills 位置：{SKILLS_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
