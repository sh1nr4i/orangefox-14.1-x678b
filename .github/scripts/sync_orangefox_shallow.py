#!/usr/bin/env python3
"""Shallow, zero-.repo OrangeFox 14.1/12.1 manifest syncer for CI runners.

Why: `repo sync` stores both `.repo/project-objects` and the checked-out
working tree simultaneously (~2x peak disk, ~70+ GB), which triggers ENOSPC
on smaller GitHub-hosted runners before the build even starts.

This script parses the exact same XML manifest + OrangeFox/sync patches,
shallow-clones each needed repo (`--depth=1 --single-branch --no-tags`),
deletes `.git` immediately after each clone (peak disk ~= 1.0x working tree),
skips unused kernel/macOS prebuilts and repos OrangeFox overwrites, creates
all `<copyfile>`/`<linkfile>` entries, applies OrangeFox patches, and clones
the managed OrangeFox repositories.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, check=check, text=True, capture_output=True)


def short_rev(rev: str) -> str:
    for prefix in ("refs/tags/", "refs/heads/"):
        if rev.startswith(prefix):
            return rev[len(prefix):]
    return rev


def clone_repo(
    url: str,
    branch: str,
    dest: Path,
    *,
    strip_git: bool = True,
    retries: int = 4,
    label: str = "",
    sparse_patterns: list[str] | None = None,
) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if sparse_patterns:
        cmd = [
            "git", "clone",
            "--depth=1",
            "--single-branch",
            "--no-tags",
            "--filter=blob:none",
            "--no-checkout",
            "-b", short_rev(branch),
            url,
            str(dest),
        ]
    else:
        cmd = [
            "git", "clone",
            "--depth=1",
            "--single-branch",
            "--no-tags",
            "-b", short_rev(branch),
            url,
            str(dest),
        ]
    last_err = ""
    for attempt in range(1, retries + 1):
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        r = subprocess.run(cmd, text=True, capture_output=True, env=env)
        if r.returncode == 0 and sparse_patterns:
            r2 = subprocess.run(
                ["git", "-C", str(dest), "sparse-checkout", "set", "--no-cone", *sparse_patterns],
                text=True, capture_output=True, env=env,
            )
            if r2.returncode == 0:
                r = subprocess.run(
                    ["git", "-C", str(dest), "checkout", "--force", "HEAD"],
                    text=True, capture_output=True, env=env,
                )
            else:
                r = r2
        if r.returncode == 0:
            if strip_git:
                git_dir = dest / ".git"
                if git_dir.exists():
                    shutil.rmtree(git_dir)
            return
        last_err = (r.stderr or r.stdout or "").strip()
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        if attempt < retries:
            wait = 2 ** attempt
            print(f"[retry {attempt}/{retries}] {label or dest}: sleeping {wait}s ({last_err[:120]})", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"Failed cloning {label or url} ({branch}) -> {dest}: {last_err}")


def parse_manifest(
    manifest_dir: Path,
    xml_name: str,
    remotes: dict[str, str],
    default_info: dict[str, str],
    projects: dict[str, tuple[str, str, ET.Element]],
) -> None:
    root = ET.parse(manifest_dir / xml_name).getroot()
    for el in root:
        if el.tag == "remote":
            remotes[el.attrib["name"]] = el.attrib["fetch"].rstrip("/")
        elif el.tag == "default":
            default_info.update(el.attrib)
        elif el.tag == "include":
            parse_manifest(manifest_dir, el.attrib["name"], remotes, default_info, projects)
        elif el.tag == "remove-project":
            rn = el.attrib.get("name")
            rp = el.attrib.get("path")
            for k in list(projects):
                p_name, p_path, _ = projects[k]
                if (rn and p_name == rn) or (rp and p_path == rp):
                    del projects[k]
        elif el.tag == "project":
            name = el.attrib["name"]
            path = el.attrib.get("path", name)
            groups = [g.strip() for g in el.attrib.get("groups", "").split(",") if g.strip()]
            if "notdefault" in groups:
                continue
            projects[path] = (name, path, el)


def apply_patch(target_dir: Path, patch_file: Path, *, required: bool) -> None:
    if not patch_file.is_file():
        if required:
            raise FileNotFoundError(f"Required patch missing: {patch_file}")
        print(f"[skip] optional patch not found: {patch_file}", flush=True)
        return
    r = run(["patch", "-p1", "--forward", "-i", str(patch_file)], cwd=target_dir, check=False)
    print(f"[patch] {patch_file.name} -> {target_dir} (rc={r.returncode})", flush=True)
    if r.stdout.strip():
        print(r.stdout.strip()[:600], flush=True)
    if r.returncode != 0:
        msg = f"Patch failed: {patch_file.name} in {target_dir}: {r.stderr.strip()}"
        if required:
            raise RuntimeError(msg)
        print(f"[warn] {msg}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--branch", required=True, choices=["14.1", "12.1"])
    ap.add_argument("--path", required=True)
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    fox_root = Path(args.path).resolve()
    fox_branch = f"fox_{args.branch}"
    if args.branch == "14.1":
        min_manifest = "https://github.com/nebrassy/platform_manifest_twrp_aosp.git"
        twrp_branch = "twrp-14"
        device_branch = "android-14"
        tw_device_branch = "android-14.1"
    else:
        min_manifest = "https://github.com/minimal-manifest-twrp/platform_manifest_twrp_aosp.git"
        twrp_branch = "twrp-12.1"
        device_branch = "android-12.1"
        tw_device_branch = "android-12.1"

    # Skip repos that OrangeFox immediately replaces + unused kernel/macOS prebuilts.
    overwritten = {
        "bootable/recovery",
        "system/update_engine",
        "system/vold",
        "external/zstd",
        "device/qcom/common",
        "device/qcom/twrp-common",
    }
    if args.branch == "14.1":
        overwritten.add("external/se_omapi")

    unused_prefixes = (
        "kernel/prebuilts/",
        "prebuilts/bazel/darwin-x86_64",
    )

    # For huge prebuilt repos in fox_14.1, fetch only the single active toolchain version
    # (saves ~25-30 GB so even 72 GiB private runners fit comfortably).
    sparse_map: dict[str, list[str]] = {}
    if args.branch == "14.1":
        sparse_map = {
            "prebuilts/clang/host/linux-x86": [
                "/*",
                "!/clang-3289846/",
                "!/clang-r450784e/",
                "!/clang-r475365b/",
                "!/clang-r487747c/",
                "!/clang-r498229b/",
                "!/docs/",
                "!/mlgo-models/",
            ],
            "prebuilts/rust": [
                "/*",
                "!/darwin-x86/",
                "!/windows-x86/",
                "!/linux-musl-x86/",
                "!/bootstrap/",
                "!/tests/",
                "!/linux-x86/1.73.0/",
                "!/linux-x86/1.74.1/",
                "!/linux-x86/1.75.0/lib/rustlib/aarch64-unknown-none/",
                "!/linux-x86/1.75.0/lib/rustlib/aarch64-unknown-uefi/",
                "!/linux-x86/1.75.0/lib/rustlib/armv7-linux-androideabi/",
                "!/linux-x86/1.75.0/lib/rustlib/armv7a-none-eabi/",
                "!/linux-x86/1.75.0/lib/rustlib/i686-linux-android/",
                "!/linux-x86/1.75.0/lib/rustlib/i686-unknown-linux-musl/",
                "!/linux-x86/1.75.0/lib/rustlib/i686-unknown-uefi/",
                "!/linux-x86/1.75.0/lib/rustlib/riscv32i-unknown-none-elf/",
                "!/linux-x86/1.75.0/lib/rustlib/riscv32imc-unknown-none-elf/",
                "!/linux-x86/1.75.0/lib/rustlib/x86_64-linux-android/",
                "!/linux-x86/1.75.0/lib/rustlib/x86_64-pc-windows-gnu/",
                "!/linux-x86/1.75.0/lib/rustlib/x86_64-unknown-linux-musl/",
                "!/linux-x86/1.75.0/lib/rustlib/x86_64-unknown-uefi/",
            ],
        }

    with tempfile.TemporaryDirectory(prefix="ofox_sync_") as tmp:
        tmp_dir = Path(tmp)
        sync_dir = tmp_dir / "sync"
        manifest_dir = tmp_dir / "manifest"

        print(f"=== Fetching OrangeFox/sync & {twrp_branch} manifest ===", flush=True)
        clone_repo("https://gitlab.com/OrangeFox/sync.git", "master", sync_dir, strip_git=True, label="OrangeFox/sync")
        clone_repo(min_manifest, twrp_branch, manifest_dir, strip_git=True, label="twrp-manifest")

        patch_rem = sync_dir / "patches" / f"patch-remove-minimal-{fox_branch}.diff"
        if args.branch == "14.1" and patch_rem.is_file():
            apply_patch(manifest_dir, patch_rem, required=False)

        remotes: dict[str, str] = {}
        default_info: dict[str, str] = {}
        projects: dict[str, tuple[str, str, ET.Element]] = {}
        parse_manifest(manifest_dir, "default.xml", remotes, default_info, projects)

        def_remote = default_info["remote"]
        def_rev = default_info["revision"]

        clone_list: list[tuple[str, str, Path, str]] = []
        skipped: list[str] = []
        copyfiles: list[tuple[Path, str, str]] = []
        linkfiles: list[tuple[Path, str, str]] = []

        for path, (name, _, el) in sorted(projects.items()):
            if path in overwritten or any(path.startswith(pref) for pref in unused_prefixes):
                skipped.append(path)
                continue
            rem = el.attrib.get("remote", def_remote)
            rev = el.attrib.get("revision", def_rev)
            url = f"{remotes[rem]}/{name}"
            dest = fox_root / path
            clone_list.append((url, rev, dest, path))
            for cf in el.findall("copyfile"):
                copyfiles.append((dest, cf.attrib["src"], cf.attrib["dest"]))
            for lf in el.findall("linkfile"):
                linkfiles.append((dest, lf.attrib["src"], lf.attrib["dest"]))

        print(f"Manifest resolved: total={len(projects)} to_clone={len(clone_list)} skipped={len(skipped)}", flush=True)
        print(f"copyfiles={len(copyfiles)} linkfiles={len(linkfiles)}", flush=True)
        print(f"Skipped unused/overwritten: {', '.join(skipped)}", flush=True)

        if args.dry_run:
            for item in clone_list[:8]:
                print("  sample:", item[3], "<-", item[0], "@", short_rev(item[1]))
            print("DRY RUN OK")
            return 0

        fox_root.mkdir(parents=True, exist_ok=True)
        done = 0
        total = len(clone_list)
        t0 = time.monotonic()
        print(f"=== Cloning {total} shallow repos (jobs={args.jobs}, stripping .git immediately) ===", flush=True)
        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            futs = {
                pool.submit(
                    clone_repo,
                    url,
                    rev,
                    dest,
                    strip_git=True,
                    label=path,
                    sparse_patterns=sparse_map.get(path),
                ): path
                for url, rev, dest, path in clone_list
            }
            for fut in as_completed(futs):
                path = futs[fut]
                fut.result()
                done += 1
                if done % 50 == 0 or done == total:
                    elapsed = int(time.monotonic() - t0)
                    free_gb = shutil.disk_usage(fox_root).free / (1024 ** 3)
                    print(f"[{done}/{total}] elapsed={elapsed}s free={free_gb:.1f}GB last={path}", flush=True)

        print("=== Applying copyfile & linkfile entries ===", flush=True)
        for src_root, src_rel, dest_rel in copyfiles:
            s = src_root / src_rel
            d = fox_root / dest_rel
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d)
            print(f"  copy: {s.relative_to(fox_root)} -> {dest_rel}", flush=True)

        for src_root, src_rel, dest_rel in linkfiles:
            s = src_root / src_rel
            d = fox_root / dest_rel
            d.parent.mkdir(parents=True, exist_ok=True)
            if d.is_symlink() or d.is_file():
                d.unlink()
            elif d.is_dir():
                shutil.rmtree(d)
            rel_target = os.path.relpath(s, d.parent)
            d.symlink_to(rel_target)
            print(f"  link: {dest_rel} -> {rel_target}", flush=True)

        # Ensure OrangeFox 14.1 extra AOSP deps exist
        if args.branch == "14.1":
            for dep in ("external/guava", "external/gflags", "hardware/google/interfaces", "hardware/google/pixel"):
                dp = fox_root / dep
                if not dp.exists():
                    print(f"[dep] cloning missing {dep}", flush=True)
                    clone_repo(
                        f"https://android.googlesource.com/platform/{dep}",
                        "android14-qpr3-release",
                        dp,
                        strip_git=True,
                        label=dep,
                    )

        print("=== Applying OrangeFox patches ===", flush=True)
        patches = sync_dir / "patches"
        apply_patch(fox_root / "build", patches / f"patch-manifest-{fox_branch}.diff", required=True)
        apply_patch(fox_root / "system", patches / f"patch-system-{fox_branch}.diff", required=False)
        apply_patch(fox_root / "vendor" / "twrp", patches / f"patch-vendor-twrp-{fox_branch}.diff", required=False)

        print("=== Cloning managed OrangeFox repositories (--depth=1) ===", flush=True)
        managed = [
            ("https://gitlab.com/OrangeFox/system/update_engine.git", fox_branch, "system/update_engine", True),
            ("https://gitlab.com/OrangeFox/system/vold.git", fox_branch, "system/vold", True),
            ("https://gitlab.com/OrangeFox/external/zstd.git", fox_branch, "external/zstd", True),
            ("https://github.com/TeamWin/android_device_qcom_common.git", tw_device_branch, "device/qcom/common", True),
            ("https://github.com/TeamWin/android_device_qcom_twrp-common.git", device_branch, "device/qcom/twrp-common", True),
            ("https://gitlab.com/OrangeFox/bootable/Recovery.git", fox_branch, "bootable/recovery", False),
            ("https://gitlab.com/OrangeFox/vendor/recovery.git", "main", "vendor/recovery", False),
        ]
        if args.branch == "14.1":
            managed.insert(5, ("https://gitlab.com/OrangeFox/external/se_omapi.git", fox_branch, "external/se_omapi", True))

        for url, rev, rel_dest, strip in managed:
            print(f"  cloning {rel_dest} ({rev})", flush=True)
            clone_repo(url, rev, fox_root / rel_dest, strip_git=strip, label=rel_dest)

    free_gb = shutil.disk_usage(fox_root).free / (1024 ** 3)
    print(f"=== Sync complete! Free disk on {fox_root}: {free_gb:.1f}GB ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
