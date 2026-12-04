#!/usr/bin/env python3
"""Fail-closed release intent and read-only release evidence checks."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
SHA = re.compile(r"[0-9a-f]{40}")
MAIN = "refs/heads/main"
PLUGIN = "at-head-tag.php"


class PolicyError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise PolicyError(message)


def valid_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) and value != "0" * 40


def version_tuple(value):
    require(isinstance(value, str) and VERSION.fullmatch(value), "Invalid stable version")
    return tuple(map(int, value.split(".")))


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args],
                            capture_output=True, text=True, check=False)
    require(result.returncode == 0, "Required Git evidence unavailable")
    return result.stdout.strip()


def version_at(root, sha):
    require(valid_sha(sha), "Invalid source commit")
    matches = re.findall(r"^ \* Version: ([^\r\n]+)$", git(root, "show", f"{sha}:{PLUGIN}"), re.M)
    require(len(matches) == 1, "Expected one committed plugin version")
    version_tuple(matches[0])
    return matches[0]


def release_intent(root, event_name, ref, sha, event):
    """Return a version only for an intentional, exact-main publication."""
    if ref != MAIN or event_name not in {"push", "workflow_dispatch"}:
        return None
    require(isinstance(event, dict) and valid_sha(sha) and git(root, "rev-parse", "HEAD") == sha,
            "Release source identity mismatch")
    current = version_at(root, sha)
    if event_name == "workflow_dispatch":
        inputs = event.get("inputs", {})
        require(isinstance(inputs, dict), "Invalid release inputs")
        requested = inputs.get("release_version", "")
        if requested == "":
            return None
        version_tuple(requested)
        require(requested == current, "Requested release version differs from committed version")
        return current
    require(event.get("ref") == MAIN and event.get("after") == sha
            and event.get("forced") is False and event.get("deleted") is False
            and event.get("created") is False, "Unsupported main push evidence")
    before = event.get("before")
    require(valid_sha(before), "Missing previous main commit")
    git(root, "merge-base", "--is-ancestor", before, sha)
    previous = version_at(root, before)
    if previous == current:
        return None
    require(version_tuple(current) > version_tuple(previous), "Version downgrade cannot publish")
    return current


def release_state(pages, tag, sha):
    """Use a successful, complete paginated release-list response; never treat errors as absence."""
    require(isinstance(tag, str) and tag.startswith("v") and valid_sha(sha), "Invalid release identity")
    version_tuple(tag[1:])
    require(isinstance(pages, list) and pages and all(isinstance(p, list) for p in pages),
            "Invalid paginated release evidence")
    matches = []
    for page in pages:
        for entry in page:
            require(isinstance(entry, dict) and isinstance(entry.get("tag_name"), str)
                    and type(entry.get("draft")) is bool and type(entry.get("prerelease")) is bool,
                    "Incomplete release-list record")
            if entry["tag_name"] == tag:
                matches.append(entry)
    require(len(matches) <= 1, "Ambiguous release identity")
    if not matches:
        return "missing"
    entry = matches[0]
    require(not entry["prerelease"], "Unexpected prerelease at stable tag")
    if not entry["draft"]:
        return "published"
    require(entry.get("target_commitish") == sha, "Existing draft targets a different or unknown commit")
    return "draft"


def verify_tag(raw, tag, sha):
    """Accept absent tags or existing tags that resolve to the exact candidate."""
    require(isinstance(tag, str) and tag.startswith("v") and valid_sha(sha), "Invalid tag identity")
    version_tuple(tag[1:])
    name = f"refs/tags/{tag}"
    refs = {}
    for line in raw.splitlines():
        parts = line.split("\t")
        require(len(parts) == 2 and valid_sha(parts[0]) and parts[1] in (name, name + "^{}")
                and parts[1] not in refs, "Invalid remote tag evidence")
        refs[parts[1]] = parts[0]
    require(not refs or name in refs, "Incomplete remote tag evidence")
    require(not refs or refs.get(name + "^{}", refs[name]) == sha, "Existing tag points to another commit")


def command(*args):
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    require(result.returncode == 0, "Required release operation failed; stop for review")
    return result.stdout


def publish_release(repository, tag, sha, run=command):
    """Publish only after positive lookup/tag evidence; no API error fallback."""
    require(isinstance(repository, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository),
            "Invalid release repository")
    require(isinstance(tag, str) and tag.startswith("v") and valid_sha(sha), "Invalid release identity")
    version_tuple(tag[1:])
    qualified_repo = "github.com/" + repository

    def lookup():
        raw = run("gh", "api", "--hostname", "github.com", "--method", "GET", "--paginate", "--slurp",
                  f"repos/{repository}/releases?per_page=100")
        return release_state(json.loads(raw), tag, sha)

    def check_tag():
        name = f"refs/tags/{tag}"
        verify_tag(run("git", "ls-remote", "--tags", "origin", name, name + "^{}"), tag, sha)

    state = lookup()
    if state == "published":
        print("Release is already published; no mutation.")
        return
    check_tag()
    if state == "missing":
        run("gh", "release", "create", tag, "--repo", qualified_repo, "--target", sha,
            "--title", f"At Head Tag {tag}", "--notes-file", "dist/release-notes.md", "--draft")
    require(lookup() == "draft", "Release no longer a matching draft")
    check_tag()
    run("gh", "release", "upload", tag, "dist/at-head-tag.zip", "--repo", qualified_repo, "--clobber")
    require(lookup() == "draft", "Release no longer a matching draft")
    check_tag()
    run("gh", "release", "edit", tag, "--repo", qualified_repo,
        "--notes-file", "dist/release-notes.md", "--draft=false", "--latest")
    print("Release commands completed; separate release evidence required.")


def public_update_pair(pages, current):
    """Select current and immediately preceding published stable versions."""
    version_tuple(current)
    require(isinstance(pages, list) and pages and all(isinstance(p, list) for p in pages),
            "Invalid paginated release evidence")
    stable = {}
    for page in pages:
        for entry in page:
            require(isinstance(entry, dict) and isinstance(entry.get("tag_name"), str)
                    and type(entry.get("draft")) is bool and type(entry.get("prerelease")) is bool,
                    "Incomplete release-list record")
            if entry["draft"] or entry["prerelease"]:
                continue
            tag = entry["tag_name"]
            require(tag.startswith("v"), "Unexpected stable release tag")
            version = version_tuple(tag[1:])
            require(version not in stable, "Ambiguous stable release version")
            stable[version] = entry
    ordered = sorted(stable)
    require(len(ordered) >= 2 and ordered[-1] == version_tuple(current),
            "Expected current and preceding stable public versions")
    for version in ordered[-2:]:
        assets = stable[version].get("assets")
        require(isinstance(assets, list) and all(isinstance(a, dict) for a in assets),
                "Missing public release assets")
        matching = [a for a in assets if a.get("name") == "at-head-tag.zip"]
        require(len(matching) == 1 and matching[0].get("state") == "uploaded"
                and type(matching[0].get("size")) is int and matching[0]["size"] > 0,
                "Expected exactly one complete public installation ZIP")
    return stable[ordered[-2]]["tag_name"], stable[ordered[-1]]["tag_name"]


def read_public_pair(repository, current, run=command):
    require(isinstance(repository, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository),
            "Invalid release repository")
    prefix = f"repos/{repository}/releases"
    pages = json.loads(run("gh", "api", "--hostname", "github.com", "--method", "GET",
                           "--paginate", "--slurp", prefix + "?per_page=100"))
    previous, tag = public_update_pair(pages, current)
    latest = json.loads(run("gh", "api", "--hostname", "github.com", "--method", "GET", prefix + "/latest"))
    require(isinstance(latest, dict) and latest.get("tag_name") == tag
            and latest.get("draft") is False and latest.get("prerelease") is False,
            "Current stable version is not the public latest release")
    return previous, tag


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("intent")
    state = sub.add_parser("state")
    state.add_argument("--releases", required=True, type=Path)
    state.add_argument("--tag", required=True)
    state.add_argument("--sha", required=True)
    tag = sub.add_parser("tag")
    tag.add_argument("--refs", required=True, type=Path)
    tag.add_argument("--tag", required=True)
    tag.add_argument("--sha", required=True)
    sub.add_parser("publish")
    sub.add_parser("smoke-pair")
    args = parser.parse_args(argv)
    try:
        if args.command == "intent":
            env = os.environ
            event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
            version = release_intent(Path.cwd(), env["GITHUB_EVENT_NAME"], env["GITHUB_REF"],
                                     env["GITHUB_SHA"], event)
            with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
                out.write(f"publish={'true' if version else 'false'}\nversion={version or ''}\n")
            print("Release intent: exact version authorized by event." if version else
                  "Release intent: no publication requested or version unchanged.")
        elif args.command == "state":
            print(release_state(json.loads(args.releases.read_text(encoding="utf-8")), args.tag, args.sha))
        elif args.command == "tag":
            verify_tag(args.refs.read_text(encoding="utf-8"), args.tag, args.sha)
        elif args.command == "smoke-pair":
            env = os.environ
            sha = env["GITHUB_SHA"]
            require(valid_sha(sha) and git(Path.cwd(), "rev-parse", "HEAD") == sha
                    and env["GITHUB_REF"] == MAIN and env["GITHUB_EVENT_NAME"] in {"push", "workflow_dispatch"},
                    "Public updater smoke source identity mismatch")
            previous, tag = read_public_pair(env["GITHUB_REPOSITORY"], version_at(Path.cwd(), sha))
            with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
                out.write(f"previous_tag={previous}\ncurrent_tag={tag}\n")
            print("Stable public update pair verified; read-only evidence.")
        else:
            env = os.environ
            sha = env["GITHUB_SHA"]
            require(valid_sha(sha) and git(Path.cwd(), "rev-parse", "HEAD") == sha
                    and env["GITHUB_REF"] == MAIN and env["GITHUB_EVENT_NAME"] in {"push", "workflow_dispatch"},
                    "Publication source identity mismatch")
            event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
            version = release_intent(Path.cwd(), env["GITHUB_EVENT_NAME"], MAIN, sha, event)
            require(version and version == env["EXPECTED_VERSION"] and "v" + version == env["RELEASE_TAG"],
                    "Missing or conflicting release intent")
            publish_release(env["GITHUB_REPOSITORY"], env["RELEASE_TAG"], sha)
    except (PolicyError, KeyError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        # Do not log event payload, API responses, credentials or arbitrary input.
        print("Release policy: " + (str(exc) if isinstance(exc, PolicyError) else "evidence unavailable"), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
