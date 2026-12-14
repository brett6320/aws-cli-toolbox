"""aws-sso-refresh: log in to every SSO token cache an account profile uses.

Only profiles that name an account (sso_account_id) are login targets.
The main org (or main profile) logs in first and opens the browser. Other
start URLs are logged in with --no-browser so the user can open the printed
URL in an alternate browser profile/container. Targets matching an [sso]
manual_login pattern (e.g. "*-ADM") never open the browser and go last.
Profiles matching an [sso] skip pattern (or --skip) are left out entirely;
--only PATTERN logs in just the matching profiles and ignores skip.

boto3 has no public SSO device-login helper, so this drives `aws sso login`,
which also maintains the token cache the CLI and boto3 read.
"""

from __future__ import annotations

import argparse
import fnmatch
import logging
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

from botocore.exceptions import BotoCoreError, ClientError

from aws_toolbox import awsconfig, config
from aws_toolbox.session import get_client, get_session

log = logging.getLogger(__name__)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--force", action="store_true", help="Log in even if the cached token is still valid")
    parser.add_argument("--main-org", help="Override [sso] main_org")
    parser.add_argument("--main-profile", help="Override [sso] main_org/main_profile with a profile")
    parser.add_argument("--list", action="store_true", help="List login targets and token status, then exit")
    parser.add_argument("--manual-login", action="append", metavar="PATTERN",
                        help="Override [sso] manual_login: profiles or sso-sessions matching PATTERN "
                             "(case-sensitive, e.g. '*-ADM') print a URL instead of opening the browser, "
                             "and go last. Repeatable")
    parser.add_argument("--skip", action="append", metavar="PATTERN",
                        help="Leave out profiles or sso-sessions matching PATTERN (case-sensitive), "
                             "in addition to [sso] skip. Repeatable")
    parser.add_argument("--only", action="append", metavar="PATTERN",
                        help="Log in only profiles or sso-sessions matching PATTERN (case-sensitive); "
                             "[sso] skip and --skip are ignored. Repeatable")


def matches(profile: awsconfig.SsoProfile, patterns: list[str]) -> bool:
    """True if the profile's name or its sso-session's name matches a pattern."""
    names = [n for n in (profile.name, profile.session) if n]
    return any(fnmatch.fnmatchcase(n, pat) for n in names for pat in patterns)


def plan_logins(
    profiles: list[awsconfig.SsoProfile], main_profile: str | None = None, main_url: str | None = None,
    manual: list[str] = (),
) -> tuple[list[awsconfig.SsoProfile], str | None]:
    """One target per token cache entry: main start URL first, `manual` matches last.

    The main URL is `main_profile`'s start URL if given, else `main_url`.
    Returns (targets, main start URL). Dedupe is by cache key, not URL: an
    sso-session and a direct-URL profile on the same URL cache separately.
    A cache entry logs in by a profile that doesn't match `manual` when it
    has one, so it is manual only if every profile sharing it matches.
    """
    by_key: dict[str, awsconfig.SsoProfile] = {}
    if main_profile:
        main = next((p for p in profiles if p.name == main_profile), None)
        if main is None:
            log.warning("Main profile %r not found or has no SSO settings", main_profile)
            main_url = None
        else:
            by_key[main.cache_key] = main
            main_url = main.start_url
    for p in profiles:
        if p.cache_key not in by_key or (matches(by_key[p.cache_key], manual) and not matches(p, manual)):
            by_key[p.cache_key] = p
    targets = list(by_key.values())
    for t in targets:
        shared = [p.name for p in profiles if p.cache_key == t.cache_key and matches(p, manual)]
        if shared and not matches(t, manual):
            log.warning("%s match manual_login but share %s's token with %s, so they log in with it; "
                        "give them their own [sso-session] to log in separately",
                        ", ".join(shared), t.cache_key, t.name)
    if main_url:
        main_url = main_url.rstrip("/")
    # Main URL's logins open the browser; keep them ahead of the rest, and
    # manual ones (URL printed, user acts on it) after everything else.
    targets.sort(key=lambda p: (matches(p, manual), p.start_url != main_url))
    return targets, main_url


def org_start_url(parser, org: dict) -> str | None:
    if org["sso_session"]:
        target = awsconfig.sso_session_target(parser, org["sso_session"])
        return target.start_url if target else None
    return org["sso_start_url"].rstrip("/") or None


def name_patterns(section: dict, key: str) -> list[str] | None:
    """[sso] key as a list of patterns (a bare string is one); None if invalid."""
    value = section.get(key, [])
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        log.error("%s: [sso] %s must be a list of name patterns", config.config_path(), key)
        return None
    return value


QUIET_LOGGERS = ("botocore.tokens", "botocore.credentials")


def credentials_work(profile: awsconfig.SsoProfile) -> bool:
    """True if the profile can call STS now.

    The cached access token may be expired while botocore can still renew
    it with the refresh token, so this is the real test before prompting.
    Only meaningful for profiles that name an account and role.
    """
    if not (profile.account_id and profile.role_name):
        return False
    # A rejected refresh token makes botocore log WARNINGs with full
    # tracebacks; here it only means "log in", so keep them out unless -v.
    quiet = [] if log.isEnabledFor(logging.DEBUG) else [logging.getLogger(n) for n in QUIET_LOGGERS]
    levels = [q.level for q in quiet]
    for q in quiet:
        q.setLevel(logging.ERROR)
    try:
        get_client("sts", get_session(profile.name, profile.region or None)).get_caller_identity()
    except (BotoCoreError, ClientError) as e:
        log.debug("Credential check for %s failed: %s", profile.name, e)
        return False
    finally:
        for q, level in zip(quiet, levels):
            q.setLevel(level)
    return True


def run(args: argparse.Namespace, cfg: dict) -> int:
    min_remaining = timedelta(minutes=int(cfg["sso"]["min_remaining_minutes"]))
    cache_dir = config.aws_dir() / "sso" / "cache"

    parser = awsconfig.read(config.aws_config_path())
    try:
        orgs = config.orgs(cfg)
    except ValueError as e:
        log.error("%s: %s", config.config_path(), e)
        return 2
    profiles = [p for p in awsconfig.sso_profiles(parser) if p.account_id]
    manual = name_patterns(cfg["sso"], "manual_login")
    skip = name_patterns(cfg["sso"], "skip")
    if manual is None or skip is None:
        return 2
    manual = args.manual_login or manual
    if args.only:
        if skip or args.skip:
            log.info("--only given; ignoring skip patterns")
        skipped = []
        profiles = [p for p in profiles if matches(p, args.only)]
        if not profiles:
            log.error("No SSO profiles with sso_account_id match --only %s", " ".join(args.only))
            return 1
    else:
        skip = skip + (args.skip or [])
        skipped = [p for p in profiles if matches(p, skip)]
        profiles = [p for p in profiles if not matches(p, skip)]
    main_org = args.main_org or cfg["sso"]["main_org"]
    if args.main_profile or not main_org:
        main_profile = args.main_profile or cfg["sso"]["main_profile"]
        if any(p.name == main_profile for p in profiles):
            targets, main_url = plan_logins(profiles, main_profile=main_profile, manual=manual)
        else:
            # Not a login target itself (no sso_account_id), but its start URL
            # still decides which logins open the browser.
            main_url = awsconfig.profile_start_url(parser, main_profile)
            if main_url is None:
                log.warning("Main profile %r not found or has no SSO settings", main_profile)
            targets, main_url = plan_logins(profiles, main_url=main_url, manual=manual)
    elif main_org not in orgs:
        log.error("main_org %r is not an [orgs.*] table in %s", main_org, config.config_path())
        return 2
    else:
        main_url = org_start_url(parser, orgs[main_org])
        if main_url is None:
            log.warning("Can't resolve [orgs.%s] start URL; no login will open the browser", main_org)
        targets, main_url = plan_logins(profiles, main_url=main_url, manual=manual)
    if not targets and skipped:
        log.warning("Every SSO profile with sso_account_id matches skip; nothing to log in")
        if not args.list:
            return 0
    elif not targets:
        log.error("No SSO profiles with sso_account_id found in %s", config.aws_config_path())
        return 1
    if skipped and not args.list:
        log.info("Skipping %s (skip)", ", ".join(p.name for p in skipped))
    if skipped and targets and main_url and not any(
            t.start_url == main_url and not matches(t, manual) for t in targets):
        log.warning("Every profile on the main start URL %s is skipped or manual_login; "
                    "no login will open the browser", main_url)

    aws = shutil.which("aws")
    if aws is None and not args.list:
        log.error("AWS CLI v2 not found on PATH")
        return 1

    now = datetime.now(timezone.utc)
    failures = 0
    for target in targets:
        expiry = awsconfig.token_expiry(target, cache_dir)
        valid = expiry is not None and expiry - now > min_remaining
        manual_target = matches(target, manual)
        is_main = target.start_url == main_url and not manual_target
        if args.list:
            if expiry is None:
                status = "missing"
            elif expiry <= now:
                status = "expired"
            else:
                status = f"{'valid' if valid else 'refresh due'}, expires {expiry:%Y-%m-%d %H:%M %Z}"
            print(f"{'*' if is_main else 'M' if manual_target else ' '} {target.name:30} {target.start_url}  [{status}]")
            continue
        if not args.force:
            if valid:
                log.info("Token for %s (%s) valid until %s; skipping", target.start_url, target.name, expiry)
                continue
            if credentials_work(target):
                log.info("Credentials for %s (%s) still work (token refreshed); skipping",
                         target.start_url, target.name)
                continue

        cmd = [aws, "sso", "login", "--profile", target.name]
        if manual_target:
            cmd.append("--no-browser")
            log.info("Logging in to %s via %s (manual_login) — open the URL below yourself; "
                     "waiting until you finish there", target.start_url, target.name)
        elif not is_main:
            cmd.append("--no-browser")
            log.info("Logging in to %s via %s — open the URL below in the matching browser profile",
                     target.start_url, target.name)
        else:
            log.info("Logging in to %s via %s (browser will open)", target.start_url, target.name)
        # Inherit stdio so the CLI's URL/code prompt reaches the user directly.
        result = subprocess.run(cmd)
        if result.returncode != 0:
            log.error("Login failed for %s (exit %d)", target.name, result.returncode)
            failures += 1
    if args.list:
        for p in skipped:
            print(f"S {p.name:30} {p.start_url}  [skipped]")
    return 1 if failures else 0
