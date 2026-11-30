#!/usr/bin/env python3
"""Local helper for the EmailUnsubscribeBuddy Thunderbird add-on.

Commands
  report     rank the senders in an inventory JSON export
  open       open one sender's unsubscribe page in your default browser
  oneclick   send RFC 8058 one-click unsubscribe POSTs (needs --yes)
  diff       compare two exports to see who kept mailing you after unsubscribing
  sweep      who kept mailing after an unsubscribe, measured against the ledger
  filters    turn that list into copy-paste Gmail / Vivaldi server-side rules

Every unsubscribe that is attempted is appended to a ledger CSV, so a re-check
two weeks later can be measured against something instead of memory.

Only the Python standard library is used. Nothing to install.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import platform
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

LEDGER_FIELDS = ["timestamp", "account", "sender", "name", "action", "detail", "status"]
DEFAULT_LEDGER = "unsubscribe-ledger.csv"
USER_AGENT = "EmailUnsubscribeBuddy/0.1 (local script)"
UNSUB_ACTIONS = {"one-click-post", "open-browser"}
GMAIL_CHUNK = 20


# --------------------------------------------------------------- inventory


def load_inventory(path):
    file = Path(path)
    if not file.is_file():
        raise SystemExit(f"No inventory file at {file}")
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise SystemExit(f"{file} is not valid JSON ({error})") from error
    senders = data.get("senders")
    if not isinstance(senders, list):
        raise SystemExit(f"{file} does not look like an EmailUnsubscribeBuddy export (no 'senders' list)")
    return data, senders


def number(sender, key):
    try:
        return int(sender.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def key_of(sender):
    return (sender.get("account", ""), sender.get("email", ""))


def label(sender):
    name = (sender.get("name") or "").strip()
    email = sender.get("email") or "?"
    if name and name.lower() != email.lower():
        return f"{name} <{email}>"
    return email


def matches(sender, needle):
    probe = needle.lower()
    return probe in (sender.get("email") or "").lower() or probe in (sender.get("name") or "").lower()


def pick_target(senders, needle):
    hits = [sender for sender in senders if matches(sender, needle)]
    if not hits:
        raise SystemExit(f"No sender matching {needle!r} in that inventory.")
    if len(hits) > 1:
        exact = [sender for sender in hits if (sender.get("email") or "").lower() == needle.lower()]
        if len(exact) == 1:
            return exact[0]
        listing = "\n".join("  " + label(sender) for sender in hits[:10])
        raise SystemExit(f"{needle!r} matches {len(hits)} senders:\n{listing}\nUse the full email address.")
    return hits[0]


def primary_url(sender):
    for url in sender.get("unsubscribe") or []:
        if isinstance(url, str) and url.lower().startswith(("http://", "https://")):
            return url
    for url in sender.get("mailto") or []:
        if isinstance(url, str):
            return url
    return ""


def mode_of(sender):
    if sender.get("oneClick") and sender.get("unsubscribe"):
        return "1-click POST"
    if sender.get("unsubscribe"):
        return "web page"
    if sender.get("mailto"):
        return "mailto"
    return "-"


# ------------------------------------------------------------------ ledger


def write_ledger(path, rows):
    ledger = Path(path)
    needs_header = not ledger.exists() or ledger.stat().st_size == 0
    with ledger.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=LEDGER_FIELDS)
        if needs_header:
            writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return ledger


def ledger_row(sender, action, detail, status):
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "account": sender.get("account", ""),
        "sender": sender.get("email", ""),
        "name": sender.get("name", ""),
        "action": action,
        "detail": detail,
        "status": status,
    }


# --------------------------------------------------------------- commands


def cmd_report(args):
    data, senders = load_inventory(args.inventory)
    rows = [sender for sender in senders if not args.bulk_only or sender.get("bulk")]
    if args.account:
        probe = args.account.lower()
        rows = [sender for sender in rows if probe in (sender.get("account") or "").lower()]
    rows.sort(key=lambda sender: (number(sender, "messages"), number(sender, "unread")), reverse=True)
    if args.top and args.top > 0:
        rows = rows[: args.top]

    window = data.get("window") or {}
    accounts = ", ".join(
        account.get("email") or account.get("name") or "?" for account in data.get("accounts") or []
    )
    print(f"Inventory: {args.inventory}")
    print(f"Generated: {data.get('generatedAt', '?')}   Window: last {window.get('days', '?')} days")
    if accounts:
        print(f"Accounts:  {accounts}")
    print(f"Senders:   {len(rows)} shown of {len(senders)} in the file")
    print()

    if not rows:
        print("Nothing to show. Try --top 0, or drop --bulk-only / --account.")
        return 0

    header = f"{'#':>3}  {'sender':<44} {'msgs':>5} {'unrd':>5}  {'unsub':<13} last seen"
    print(header)
    print("-" * (len(header) + 4))
    for index, sender in enumerate(rows, 1):
        print(
            f"{index:>3}  {label(sender)[:44]:<44} {number(sender, 'messages'):>5} "
            f"{number(sender, 'unread'):>5}  {mode_of(sender):<13} {(sender.get('lastSeen') or '')[:10]}"
        )

    print()
    print("Next steps:")
    print(f"  python unsubscribe.py oneclick --inventory {args.inventory} --sender <email> --yes")
    print(f"  python unsubscribe.py open     --inventory {args.inventory} --sender <email>")
    return 0


def post_one_click(url, timeout):
    request = urllib.request.Request(
        url,
        data=b"List-Unsubscribe=One-Click",
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return True, f"HTTP {response.status}"
    except urllib.error.HTTPError as error:
        return False, f"HTTP {error.code}"
    except Exception as error:
        return False, f"{type(error).__name__}: {error}"


def cmd_oneclick(args):
    _, senders = load_inventory(args.inventory)

    if args.sender:
        candidates = [pick_target(senders, args.sender)]
    else:
        candidates = [
            sender for sender in senders if sender.get("bulk") and sender.get("oneClick") and sender.get("unsubscribe")
        ]
        candidates.sort(key=lambda sender: number(sender, "messages"), reverse=True)
        if args.top:
            candidates = candidates[: args.top]

    chosen = [sender for sender in candidates if sender.get("oneClick") and sender.get("unsubscribe")]
    if not chosen:
        print("No one-click senders matched. Use 'report' to see who offers what, or 'open' for web pages.")
        return 0

    print(f"{len(chosen)} one-click request(s) ready:")
    for sender in chosen:
        print(f"  {label(sender)}  ->  {primary_url(sender)}")
    print()

    if not args.yes:
        print("Nothing sent. Re-run with --yes to send these POSTs.")
        return 0

    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        pending = [(sender, pool.submit(post_one_click, primary_url(sender), args.timeout)) for sender in chosen]
        for sender, future in pending:
            ok, detail = future.result()
            results.append((sender, ok, detail))

    rows = [
        ledger_row(sender, "one-click-post", primary_url(sender), detail if ok else f"failed: {detail}")
        for sender, ok, detail in results
    ]
    ledger = write_ledger(args.ledger, rows)

    for sender, ok, detail in results:
        mark = "ok  " if ok else "fail"
        print(f"  {mark} {label(sender)[:52]:<52} {detail}")

    failures = [entry for entry in results if not entry[1]]
    print()
    print(f"{len(results) - len(failures)} accepted, {len(failures)} failed. Ledger: {ledger}")
    if failures:
        print("For the failures, use 'open' and click through the page by hand.")
        print("A 403 usually means the sender requires a real browser session.")
    return 0


def open_in_browser(url):
    if platform.system() == "Windows":
        os.startfile(url)  # noqa: S606 - the user asked for this URL to open
        return True
    import webbrowser

    return webbrowser.open(url)


def cmd_open(args):
    _, senders = load_inventory(args.inventory)
    sender = pick_target(senders, args.sender)
    url = primary_url(sender)
    if not url:
        raise SystemExit(f"{label(sender)} has no unsubscribe link in this inventory (no List-Unsubscribe header).")

    if not args.yes:
        print(f"Would open: {url}")
        print("Add --yes to open it in your default browser.")
        return 0

    if not open_in_browser(url):
        print("Could not launch a browser. Open this by hand:")
        print(url)
        return 1

    write_ledger(args.ledger, [ledger_row(sender, "open-browser", url, "opened")])
    print(f"Opened {label(sender)} in your default browser.")
    print(f"Logged to {args.ledger}")
    return 0


def cmd_diff(args):
    _, before = load_inventory(args.before)
    _, after = load_inventory(args.after)
    index = {key_of(sender): sender for sender in after}

    still = []
    quiet = []
    for old in before:
        new = index.get(key_of(old))
        if not new:
            quiet.append((old, "no mail at all in the new export"))
            continue
        old_last = old.get("lastSeen") or ""
        new_last = new.get("lastSeen") or ""
        if new_last > old_last:
            delta = max(number(new, "messages") - number(old, "messages"), 1)
            still.append((new, f"+{delta} message(s), latest {new_last[:10]}"))
        else:
            quiet.append((new, f"nothing since {new_last[:10] or '?'}"))

    print(f"Before: {args.before}")
    print(f"After:  {args.after}")
    print()
    print(f"Still arriving ({len(still)}):")
    if not still:
        print("  none - clean")
    for sender, why in sorted(still, key=lambda pair: number(pair[0], "messages"), reverse=True):
        print(f"  {label(sender)[:44]:<44} {why}")

    print()
    print(f"Quiet ({len(quiet)}):")
    for sender, why in quiet[:20]:
        print(f"  {label(sender)[:44]:<44} {why}")
    if len(quiet) > 20:
        print(f"  ... and {len(quiet) - 20} more")
    return 0


# ------------------------------------------------------------------- sweep


def parse_stamp(text):
    """Ledger timestamps and inventory dates are ISO 8601; be forgiving."""
    value = str(text or "").strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def load_ledger(path):
    ledger = Path(path)
    if not ledger.is_file():
        raise SystemExit(f"No ledger at {ledger}. Run 'oneclick' or 'open' first.")
    with ledger.open(newline="", encoding="utf-8") as handle:
        return [row for row in csv.DictReader(handle) if (row.get("sender") or "").strip()]


def latest_attempts(rows, grace_days):
    """Latest real unsubscribe attempt per (account, sender), and the ones old enough to judge."""
    latest = {}
    for row in rows:
        action = (row.get("action") or "").strip()
        if action not in UNSUB_ACTIONS:
            continue
        stamp = parse_stamp(row.get("timestamp"))
        if not stamp:
            continue
        key = ((row.get("account") or "").strip().lower(), (row.get("sender") or "").strip().lower())
        previous = latest.get(key)
        if previous is None or stamp > previous["at"]:
            latest[key] = {"at": stamp, "action": action, "status": (row.get("status") or "").strip()}
    cutoff = datetime.now(timezone.utc) - timedelta(days=grace_days)
    ready = {key: value for key, value in latest.items() if value["at"] <= cutoff}
    return latest, ready


def chunked(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def cmd_sweep(args):
    _, senders = load_inventory(args.inventory)
    rows = load_ledger(args.ledger)
    if args.account:
        probe = args.account.lower()
        rows = [row for row in rows if probe in (row.get("account") or "").lower()]

    attempts, ready = latest_attempts(rows, args.grace)
    print(f"Ledger:    {args.ledger}")
    print(f"Inventory: {args.inventory}")
    if not attempts:
        print()
        print("No unsubscribe attempts in that ledger yet. Run 'oneclick' or 'open' first,")
        print("then rescan and come back - the sweep needs something to measure against.")
        return 0

    print(
        f"Attempts:  {len(attempts)}  ({len(ready)} at least {args.grace} day(s) old, "
        f"{len(attempts) - len(ready)} too recent to judge)"
    )
    print()
    if not ready:
        print(f"Give it time. Nothing here is older than {args.grace} days; a rescan in two weeks is the honest test.")
        return 0

    index = {((sender.get("account") or "").lower(), (sender.get("email") or "").lower()): sender for sender in senders}
    still = []
    quiet = []
    gone = []
    for key, attempt in ready.items():
        sender = index.get(key)
        if sender is None:
            gone.append((key, attempt))
            continue
        last = parse_stamp(sender.get("lastSeen"))
        if last and last > attempt["at"]:
            still.append((sender, attempt, last))
        else:
            quiet.append((sender, attempt, last))

    still.sort(key=lambda entry: (entry[2], number(entry[0], "messages")), reverse=True)

    print(f"Still arriving ({len(still)}):")
    if not still:
        print("  none - every unsubscribe held")
    for sender, attempt, last in still:
        note = ""
        if attempt["status"].lower().startswith("failed"):
            note = f"  [attempt failed: {attempt['status'][:40]}]"
        print(
            f"  {label(sender)[:40]:<40} {number(sender, 'messages'):>4} msgs  "
            f"unsub {attempt['at'].date()}  latest {last.date()}{note}"
        )
    print()

    print(f"Quiet ({len(quiet)}):")
    for sender, attempt, last in quiet[:15]:
        print(f"  {label(sender)[:40]:<40} nothing since {last.date() if last else '?'}")
    if len(quiet) > 15:
        print(f"  ... and {len(quiet) - 15} more")
    print()

    if gone:
        print(f"Gone from the mailbox entirely ({len(gone)}):")
        for (account, email), _attempt in gone[:10]:
            print(f"  {email[:40]:<40} {account}")
        print()

    if still and args.write:
        payload = {
            "app": "emailunsubscribe-buddy",
            "format": 1,
            "kind": "still-arriving",
            "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "graceDays": args.grace,
            "senders": [
                {
                    "account": sender.get("account", ""),
                    "email": sender.get("email", ""),
                    "name": sender.get("name", ""),
                    "messages": number(sender, "messages"),
                    "lastSeen": sender.get("lastSeen", ""),
                    "attemptedAt": attempt["at"].isoformat(timespec="seconds"),
                    "action": attempt["action"],
                    "status": attempt["status"],
                }
                for sender, attempt, _last in still
            ],
        }
        target = Path(args.write)
        target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {target} - {len(still)} sender(s), ready for 'filters --from {target.name}'.")
        print()

    if still:
        print("They ignored you once; they will ignore the form again. Block them at the server:")
        source = args.write or "still-arriving.json"
        print(f"  python unsubscribe.py sweep   --inventory {args.inventory} --write {source}")
        print(f"  python unsubscribe.py filters --from {source}")
    elif quiet:
        print("Nothing to escalate. Re-check once more in a fortnight if you want the habit gone for good.")
    return 0


# ----------------------------------------------------------------- filters


def provider_for(account):
    return "gmail" if account.endswith(("@gmail.com", "@googlemail.com")) else "vivaldi"


def gather_targets(args):
    groups = {}
    if args.senders:
        for chunk in args.senders:
            for token in chunk.replace(";", ",").split(","):
                email = token.strip().lower()
                if email and email not in groups.setdefault("", []):
                    groups[""].append(email)
    if args.source:
        _, rows = load_inventory(args.source)
        for row in rows:
            email = (row.get("email") or "").strip().lower()
            if not email:
                continue
            account = (row.get("account") or "").strip().lower()
            if email not in groups.setdefault(account, []):
                groups[account].append(email)
    groups = {account: emails for account, emails in groups.items() if emails}
    if not groups:
        raise SystemExit("Nothing to filter. Pass --senders a@b,c@d, or --from an inventory / sweep file.")
    return groups


def gmail_filter_xml(emails, account, target, label_name):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    action = {
        "trash": ("shouldTrash", "true"),
        "junk": ("shouldTrash", "true"),
        "archive": ("shouldArchive", "true"),
        "label": ("label", label_name),
    }[target]
    lines = [
        "<?xml version='1.0' encoding='UTF-8'?>",
        "<feed xmlns='http://www.w3.org/2005/Atom' xmlns:apps='http://schemas.google.com/apps/2006'>",
        "  <title>Mail Filters</title>",
        "  <id>tag:mail.google.com,2008:filters:emailunsubscribe-buddy</id>",
        f"  <updated>{stamp}</updated>",
        "  <author>",
        "    <name>EmailUnsubscribeBuddy</name>",
        f"    <email>{xml_escape(account or 'me@example.com')}</email>",
        "  </author>",
    ]
    for chunk in chunked(emails, GMAIL_CHUNK):
        criteria = "(" + " OR ".join(chunk) + ")"
        digest = int(hashlib.sha1(criteria.encode("utf-8")).hexdigest()[:12], 16)
        lines += [
            "  <entry>",
            "    <category term='filter'/>",
            "    <title>Mail Filter</title>",
            f"    <id>tag:mail.google.com,2008:filter:{digest}</id>",
            f"    <updated>{stamp}</updated>",
            "    <content/>",
            f"    <apps:property name='from' value='{xml_escape(criteria)}'/>",
            f"    <apps:property name='{action[0]}' value='{xml_escape(action[1])}'/>",
            "  </entry>",
        ]
    lines.append("</feed>")
    return "\n".join(lines) + "\n"


def gmail_lines(account, emails, target, label_name, xml_written):
    title = f"Gmail - {account}" if account else "Gmail"
    lines = [title]
    if target == "junk":
        lines.append("  Gmail filters cannot move mail to Spam, so these delete instead.")
        lines.append("  Spam is the one action you have to do by hand: select all, then Report spam.")
    if xml_written:
        lines.append(f"  Easiest: Settings > Filters > Import filters > {xml_written} > Create filters")
        lines.append("  Then check the list below against what was created.")
    lines.append("  Or by hand: Settings > Filters > Create a new filter")
    for chunk in chunked(emails, GMAIL_CHUNK):
        if target == "label":
            action = f"Apply the label: {label_name}"
        elif target == "archive":
            action = "Skip the Inbox (Archive it)"
        else:
            action = "Delete it"
        lines.append(f"    From:  ({' OR '.join(chunk)})")
        lines.append(f"    Create filter > {action}")
    return lines


def vivaldi_lines(account, emails, target):
    where = {"trash": "Trash", "junk": "Junk", "archive": "Archive", "label": "Archive"}[target]
    title = f"Vivaldi Webmail - {account}" if account else "Vivaldi Webmail"
    lines = [title, f"  Settings > Filters > Add filter, action 'Move to {where}', for each address:"]
    for email in emails:
        lines.append(f"    From  contains  {email}")
    lines.append("")
    lines.append("  If the account offers a Sieve / script import, this one block covers all of them:")
    lines.append("")
    quoted = ", ".join('"' + email.replace("\\", "\\\\").replace('"', '\\"') + '"' for email in emails)
    for line in [
        'require ["fileinto"];',
        "",
        "# Senders that kept mailing after an unsubscribe.",
        "if anyof (",
        f'    header :contains "From" [{quoted}]',
        ") {",
        f'    fileinto "{where}";',
        "    stop;",
        "}",
    ]:
        lines.append("    " + line if line else "")
    return lines


def cmd_filters(args):
    groups = gather_targets(args)
    xml_written = ""

    if args.xml:
        gmail_accounts = [account for account in groups if account and provider_for(account) == "gmail"]
        if not gmail_accounts and any(groups):
            raise SystemExit("--xml only makes sense for a Gmail account, and none is in that list. Drop --xml.")
        xml_account = gmail_accounts[0] if gmail_accounts else ""
        xml_emails = groups.get(xml_account, []) if xml_account else [email for emails in groups.values() for email in emails]
        target = "trash" if args.target == "junk" else args.target
        Path(args.xml).write_text(gmail_filter_xml(xml_emails, xml_account, target, args.label), encoding="utf-8")
        xml_written = args.xml

    out = []
    for account in sorted(groups, key=lambda name: (name == "", name)):
        emails = groups[account]
        provider = args.provider if args.provider != "auto" else (provider_for(account) if account else "both")
        if provider in ("gmail", "both"):
            out.extend(gmail_lines(account, emails, args.target, args.label, xml_written))
            out.append("")
        if provider in ("vivaldi", "both"):
            out.extend(vivaldi_lines(account, emails, args.target))
            out.append("")

    text = "\n".join(out).rstrip() + "\n"
    print(text, end="")
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print()
        print(f"Saved to {args.out}")
    return 0


# ------------------------------------------------------------------- entry


def build_parser():
    parser = argparse.ArgumentParser(
        prog="unsubscribe.py",
        description="Rank, unsubscribe and re-check the senders found by the EmailUnsubscribeBuddy add-on.",
    )
    parser.add_argument("--ledger", default=DEFAULT_LEDGER, help=f"ledger CSV path (default: {DEFAULT_LEDGER})")
    sub = parser.add_subparsers(dest="command", required=True)

    report = sub.add_parser("report", help="rank senders from an inventory export")
    report.add_argument("--inventory", required=True)
    report.add_argument("--top", type=int, default=25, help="rows to show (0 = all)")
    report.add_argument("--bulk-only", action="store_true", help="hide senders that do not look like bulk mail")
    report.add_argument("--account", help="only senders from this account (substring of the address)")
    report.set_defaults(func=cmd_report)

    oneclick = sub.add_parser("oneclick", help="send RFC 8058 one-click POSTs")
    oneclick.add_argument("--inventory", required=True)
    oneclick.add_argument("--sender", help="a single sender; omit to use every one-click sender")
    oneclick.add_argument("--top", type=int, default=0, help="limit how many senders are attempted")
    oneclick.add_argument("--jobs", type=int, default=4, help="parallel requests (default: 4)")
    oneclick.add_argument("--timeout", type=float, default=20.0, help="per-request timeout in seconds")
    oneclick.add_argument("--yes", action="store_true", help="actually send the requests")
    oneclick.set_defaults(func=cmd_oneclick)

    opener = sub.add_parser("open", help="open a sender's unsubscribe page in your browser")
    opener.add_argument("--inventory", required=True)
    opener.add_argument("--sender", required=True)
    opener.add_argument("--yes", action="store_true", help="actually open the browser")
    opener.set_defaults(func=cmd_open)

    diff = sub.add_parser("diff", help="compare two exports and report who kept mailing")
    diff.add_argument("--before", required=True)
    diff.add_argument("--after", required=True)
    diff.set_defaults(func=cmd_diff)

    sweep = sub.add_parser("sweep", help="who kept mailing after an unsubscribe")
    sweep.add_argument("--inventory", required=True, help="a fresh rescan export")
    sweep.add_argument("--grace", type=int, default=7, help="ignore attempts younger than this many days (default: 7)")
    sweep.add_argument("--account", help="only attempts for this account (substring of the address)")
    sweep.add_argument("--write", help="save the still-arriving senders as JSON for 'filters --from'")
    sweep.set_defaults(func=cmd_sweep)

    filters = sub.add_parser("filters", help="generate Gmail / Vivaldi rules for senders that keep mailing")
    pick = filters.add_mutually_exclusive_group(required=True)
    pick.add_argument("--senders", action="append", help="comma-separated addresses (quote it, repeatable)")
    pick.add_argument("--from", dest="source", help="a sweep JSON or inventory JSON file")
    filters.add_argument(
        "--provider", choices=["auto", "gmail", "vivaldi", "both"], default="auto", help="default: from the account address"
    )
    filters.add_argument("--target", choices=["trash", "junk", "archive", "label"], default="trash")
    filters.add_argument("--label", default="Unsubscribed", help="label name for --target label")
    filters.add_argument("--xml", help="also write a Gmail filter file you can import")
    filters.add_argument("--out", help="save the printed instructions to a file")
    filters.set_defaults(func=cmd_filters)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
