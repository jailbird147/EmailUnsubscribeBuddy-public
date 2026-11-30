# EmailUnsubscribeBuddy

Reads the headers already in your Thunderbird mailboxes, groups them by **account + sender**,
and gives you a ranked list of who is filling your inbox. Then a small local script unsubscribes
the ones you approve, writes a ledger, and two weeks later you can measure whether it worked.

Nothing leaves your computer. No account passwords, no mail bodies, no uploads.

```
extension/            Thunderbird add-on (read-only, local)
  manifest.json
  app.html / app.js   the scanner page
  popup.html / .js    toolbar launcher
tools/unsubscribe.py  one-click POSTs, ledger, browser handoff, re-check, filter rules
SKILL.md              how an AI assistant should drive this with you
```

## 1. Install the add-on

**Try it first (nothing signed, lasts until Thunderbird restarts):**

1. Thunderbird → Tools → Developer Tools → **about:debugging**
2. *This Thunderbird* → **Load Temporary Add-on…**
3. Pick `extension/manifest.json`

The add-on's button appears in the toolbar. You can also find it in Tools → Add-ons.

**Keep it permanently:**

1. Zip the *contents* of `extension/` — you want `manifest.json` at the top of the zip,
   not inside a folder. `EmailUnsubscribeBuddy.xpi` in this folder is already built.
2. Sign in at <https://addons.thunderbird.net/developers/> and upload it as an **unlisted** add-on.
   Unlisted means: signed and installable, but not publicly searchable. No review queue to wait on.
3. Download the signed `.xpi` and install it (Tools → Add-ons → gear → Install Add-on From File).

Thunderbird blocks unsigned add-ons in the release channel, which is why step 2 exists.

## 2. Scan

Click the toolbar button → **Open the scanner** → **Scan mailboxes**.

- Defaults: last 90 days, max 800 messages per folder, including All Mail / archive.
- Gmail shows the same message in Inbox, All Mail and each label. The scanner de-duplicates by
  Message-ID, so a message is counted once per account, not two or three times.
- Trash, Junk, Sent, Drafts and Templates are skipped.
- Scanning reads message headers one at a time. A few hundred messages takes a minute or two;
  thousands take longer. Raise *Max messages per folder* only if you need to.
- Encrypted or still-downloading messages are skipped silently.

You get a table: sender, account, message count, unread count, how they let you unsubscribe
(`1-click POST`, `web page`, `mailto`, `none`), and last seen date. Click **Copy link** to grab
the raw unsubscribe URL.

Then **Save inventory.json** and put it somewhere you'll find again, e.g. `Documents/mail/`.

## 3. Work through it

Open a terminal in the folder with the script and the inventory:

```bat
cd %USERPROFILE%\Documents\mail
python unsubscribe.py report --inventory inventory.json
```

That prints a ranked table. Then, per sender (or all one-click senders at once):

```bat
:: send the RFC 8058 one-click POSTs
python unsubscribe.py oneclick --inventory inventory.json --sender "news@example.com" --yes

:: everything that offers one-click, biggest first
python unsubscribe.py oneclick --inventory inventory.json --top 10 --yes

:: senders that only have a web page: open it in your real browser
python unsubscribe.py open --inventory inventory.json --sender "deals@example.com" --yes
```

Every attempt is appended to `unsubscribe-ledger.csv` (account, sender, action, URL, result, time).
Keep that file — it's the thing the re-check is measured against.

`--yes` is required on purpose. Without it the script prints what it *would* do and stops.

## 4. Re-check after two weeks

Odd request patterns are the point of the ledger. To see who ignored you:

1. Run the scan again with the same window settings, save `inventory-2.json`.
2. Then:

```bat
python unsubscribe.py diff --before inventory.json --after inventory-2.json
```

"Still arriving" lists senders whose newest message is *newer* than it was in the first export,
with the count that arrived in between. Senders with behaviour you can't stand get promoted from
"unsubscribe" to "filter" — that's the next section.

## 5. When they keep mailing

A sender that ignores an unsubscribe usually ignores the second request too. Rather than chasing
them, let the server drop the mail before Thunderbird ever sees it. `sweep` finds them; `filters`
writes the rule.

```bat
:: measured against the ledger, using the fresh export
python unsubscribe.py sweep --inventory inventory-2.json --write still-arriving.json

:: copy-paste rules for whatever it found
python unsubscribe.py filters --from still-arriving.json

:: or straight from a list of addresses, both providers
python unsubscribe.py filters --senders "deals@shop.example,news@example.com" --provider both
```

`sweep` only judges senders you actually tried to unsubscribe from, and only attempts at least 7
days old (`--grace`); anything newer is "too recent to judge" and left alone. It splits the result
three ways: **still arriving** (mail newer than your attempt), **quiet**, and **gone from the
mailbox entirely**.

`filters` prints Gmail steps with the addresses merged into one `from:(a OR b)` search, Vivaldi
rules one line per address, and a Sieve block for accounts that accept a script import. Useful
options: `--target trash|junk|archive|label`, `--label "Blocked"`, `--xml gmail-filters.xml` to
write a file Gmail itself can import (Settings → Filters → Import filters), `--out filters.txt` to
save what it printed.

Gmail filters cannot move mail to Spam, so `--target junk` deletes instead and says so on screen.
A filter hides mail; it does not stop the sender from holding your address. That is the honest
ceiling of this tool, and usually enough.

## What each result means

| Result | Meaning | What to do |
| --- | --- | --- |
| `HTTP 200` | The sender processed your opt-out | Nothing, verify in two weeks |
| `HTTP 403` | Endpoint refuses non-browser clients | Use `open` and click through |
| `HTTP 404/410` | Old endpoint, sender still lists it | Use `open`, or filter them |
| timeout / DNS | Endpoint is dead | Filter them |
| `mailto` only | They want an email | `open` composes it from the right identity |

## When unsubscribing isn't enough

Both of your providers filter on the server, so a rule keeps working when Thunderbird is closed.
Neither exposes an API for creating rules, so this stays a two-minute manual step:

- **Gmail:** Settings → Filters → Create a new filter → `from:(sender@example.com)` → *Delete it*
  (safer than "Skip the Inbox" if you want an audit trail in All Mail).
- **Vivaldi webmail:** Settings → Filters → new rule on *From* containing the address → move to Trash.

## Honest limitations

- The add-on has only been syntax-checked here, not run inside a real Thunderbird. First scan of a
  small window is the real test; if a folder returns nothing, raise *Max messages per folder*.
- Header-only detection means a sender that never sets `List-Unsubscribe`, `List-Id` or
  `Precedence: bulk` looks like a person. Those are the ones a server-side filter handles.
- Logged-out one-click POSTs are supposed to work per RFC 8058. Some senders quietly don't honour
  them. That's what the ledger and the two-week re-check are for.
- `sweep` compares your ledger timestamp with each sender's newest message, so it cannot see mail
  you already deleted by hand, and a sender that mails again under a different address looks quiet.
- The Gmail filter file is Google's documented import format; it has only been validated as XML
  here, not imported into a live Gmail account. The printed manual steps do the same thing.
- The script never solves CAPTCHAs or signs into anything. When a page wants a human, it hands the
  URL to your real browser and waits for you.
