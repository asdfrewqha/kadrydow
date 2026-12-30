#!/usr/bin/env python3
"""Cross-platform GitHub branch rollout & rollback manager for KadroPipeline.

Usage:
  python scripts/git_deploy.py status
  python scripts/git_deploy.py feature <name>
  python scripts/git_deploy.py rollout [vX.Y.Z] [--skip-tests] [--no-push]
  python scripts/git_deploy.py pull [--branch main]
  python scripts/git_deploy.py rollback [tag_or_commit] [--revert-main] [--no-push]
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(cmd: list[str], check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(ROOT),
        check=check,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=capture,
    )


def git_out(*args: str, check: bool = True) -> str:
    proc = run(["git", *args], check=check, capture=True)
    return (proc.stdout or "").strip()


def current_branch() -> str:
    return git_out("rev-parse", "--abbrev-ref", "HEAD")


def is_clean() -> bool:
    return not git_out("status", "--porcelain")


def release_tags() -> list[str]:
    out = git_out("tag", "--list", "v*", "--sort=-creatordate", check=False)
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def backup_tags() -> list[str]:
    out = git_out("tag", "--list", "backup/*", "--sort=-creatordate", check=False)
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def next_patch_tag() -> str:
    for tag in release_tags():
        m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag)
        if m:
            maj, min_, pat = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return f"v{maj}.{min_}.{pat + 1}"
    return "v1.0.0"


def ensure_clean_tree() -> None:
    if not is_clean():
        print("ОШИБКА: Есть незакоммиченные изменения. Сначала сделайте commit или stash.", file=sys.stderr)
        print(git_out("status", "-s"), file=sys.stderr)
        sys.exit(1)


def create_safety_tag(prefix: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"backup/{prefix}-{stamp}"
    run(["git", "tag", name, "HEAD"])
    print(f"Создана точка отката: {name}")
    return name


def run_tests() -> None:
    print("Запуск тестов (pytest tests -q)...")
    proc = run([sys.executable, "-m", "pytest", "tests", "-q"], check=False)
    if proc.returncode != 0:
        print("ОШИБКА: Тесты не прошли — раскатка отменена.", file=sys.stderr)
        sys.exit(proc.returncode)


def cmd_status(_args: argparse.Namespace) -> None:
    branch = current_branch()
    sha = git_out("rev-parse", "--short", "HEAD")
    clean = is_clean()
    rtags = release_tags()
    btags = backup_tags()
    print("=== Статус Git / KadroPipeline ===")
    print(f"Текущая ветка : {branch}")
    print(f"Текущий коммит: {sha}")
    print(f"Рабочее дерево: {'чисто' if clean else 'есть несохранённые правки'}")
    print(f"Релизные теги : {', '.join(rtags[:10]) if rtags else '(нет)'}")
    print(f"Точки отката  : {', '.join(btags[:5]) if btags else '(нет)'}")


def cmd_feature(args: argparse.Namespace) -> None:
    ensure_clean_tree()
    clean_name = re.sub(r"[^a-zA-Z0-9._-]+", "-", args.name.strip()).strip("-")
    if not clean_name:
        print("ОШИБКА: Укажите имя ветки.", file=sys.stderr)
        sys.exit(1)
    branch_name = f"feat/{clean_name}"
    existing = git_out("branch", "--list", branch_name)
    if existing:
        run(["git", "checkout", branch_name])
        print(f"Переключились на существующую ветку {branch_name}")
    else:
        run(["git", "checkout", "develop"])
        run(["git", "checkout", "-b", branch_name, "develop"])
        print(f"Создана ветка {branch_name} от develop")


def cmd_rollout(args: argparse.Namespace) -> None:
    ensure_clean_tree()
    if not args.skip_tests:
        run_tests()

    start_branch = current_branch()
    tag = args.tag or next_patch_tag()

    # 1. Merge active feature/hotfix branch into develop
    if start_branch not in ("main", "develop", "HEAD"):
        print(f"Слияние {start_branch} -> develop ...")
        run(["git", "checkout", "develop"])
        run(["git", "merge", "--no-ff", start_branch, "-m", f"Merge branch '{start_branch}' into develop"])

    # 2. Merge develop into main
    print("Слияние develop -> main ...")
    run(["git", "checkout", "main"])
    run(["git", "merge", "--no-ff", "develop", "-m", f"Release {tag}"])

    # 3. Create annotated tag
    if tag not in release_tags():
        run(["git", "tag", "-a", tag, "-m", f"Release {tag}"])
        print(f"Создан релизный тег: {tag}")
    else:
        print(f"Тег {tag} уже существует, пропускаю создание тега.")

    # 4. Push to origin
    if not args.no_push:
        print("Отправка develop, main и тегов на GitHub (origin)...")
        run(["git", "push", "origin", "develop", "main", "--tags"])
    print(f"Раскатка {tag} завершена успешно!")


def cmd_pull(args: argparse.Namespace) -> None:
    ensure_clean_tree()
    create_safety_tag("pre-pull")
    target = args.branch
    print(f"Загрузка обновлений из origin/{target}...")
    run(["git", "fetch", "origin", "--tags"])
    old_req = git_out("show", "HEAD:requirements.txt", check=False)
    run(["git", "checkout", target])
    run(["git", "merge", "--ff-only", f"origin/{target}"])
    new_req = (ROOT / "requirements.txt").read_text(encoding="utf-8", errors="replace")
    if old_req.strip() != new_req.strip():
        if sys.prefix != sys.base_prefix:
            print("Обнаружены изменения в requirements.txt — обновляю зависимости в venv...")
            run([sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")])
        else:
            print("Обнаружены изменения в requirements.txt — перезапустите Docker Compose (./Start_Mac.command или Start_Docker_Windows.bat) для пересборки образа.")
    print(f"Обновление завершено. Текущая версия: {git_out('rev-parse', '--short', 'HEAD')}")


def _pick_rollback_target(explicit: str) -> str:
    if explicit:
        return explicit
    rtags = release_tags()
    if len(rtags) >= 2:
        return rtags[1]
    btags = backup_tags()
    if btags:
        return btags[0]
    if rtags:
        return rtags[0]
    print("ОШИБКА: Не найдены теги для автоматического отката. Укажите тег или коммит вручную.", file=sys.stderr)
    sys.exit(1)


def cmd_rollback(args: argparse.Namespace) -> None:
    ensure_clean_tree()
    target = _pick_rollback_target(args.target or "")
    create_safety_tag("pre-rollback")

    if args.revert_main:
        print(f"Выполняю безопасный откат ветки main к состоянию {target} (новым коммитом)...")
        run(["git", "checkout", "main"])
        # Restore exact tracked file tree of target commit/tag without rewriting history
        # (untracked data/, bin/, .venv/, logs/, tmp/ remain untouched!)
        tracked_roots = ["app", "static", "tests", "presets", ".github", "scripts", "kadro_pipeline"]
        run(["git", "rm", "-rf", "--ignore-unmatch", *tracked_roots])
        run(["git", "checkout", target, "--", "."])
        run(["git", "add", "-A"])
        run(["git", "commit", "-m", f"Rollback main to {target}"])
        tag = next_patch_tag()
        run(["git", "tag", "-a", tag, "-m", f"Rollback release to {target}"])
        print(f"Создан коммит отката и тег {tag}.")
        if not args.no_push:
            run(["git", "push", "origin", "main", "--tags"])
    else:
        print(f"Переключение локальной машины на версию {target} (detached HEAD)...")
        run(["git", "checkout", target])
        print(f"Готово! Сейчас активна версия {target}.")
        print("Чтобы вернуться на последнюю версию: python scripts/git_deploy.py pull --branch main")


def main() -> None:
    parser = argparse.ArgumentParser(description="KadroPipeline Git Rollout/Rollback Manager")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Показать ветку, коммит и доступные теги")

    p_feat = sub.add_parser("feature", help="Создать ветку feat/<name> от develop")
    p_feat.add_argument("name")

    p_roll = sub.add_parser("rollout", help="Прогнать тесты, слить в develop/main, поставить тег и запушить")
    p_roll.add_argument("tag", nargs="?", default="")
    p_roll.add_argument("--skip-tests", action="store_true")
    p_roll.add_argument("--no-push", action="store_true")

    p_pull = sub.add_parser("pull", help="Создать точку отката и обновиться с GitHub")
    p_pull.add_argument("--branch", default="main")

    p_rb = sub.add_parser("rollback", help="Откатиться на предыдущий тег или указанный коммит")
    p_rb.add_argument("target", nargs="?", default="")
    p_rb.add_argument("--revert-main", action="store_true", help="Откатить ветку main новым коммитом без force-push")
    p_rb.add_argument("--no-push", action="store_true")

    args = parser.parse_args()
    {
        "status": cmd_status,
        "feature": cmd_feature,
        "rollout": cmd_rollout,
        "pull": cmd_pull,
        "rollback": cmd_rollback,
    }[args.command](args)


if __name__ == "__main__":
    main()
