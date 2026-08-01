# Building and taking it to the counter

## Build

Open PowerShell in this folder and run:

```powershell
.\build.ps1
```

That creates a virtual environment, installs dependencies, runs the test suite,
and produces `dist\BetterSearch.exe`. First run takes a few minutes, mostly
downloading Qt. Later runs are much faster.

For a **first field test**, consider:

```powershell
.\build.ps1 -OneDir
```

A folder build launches noticeably faster — a one-file exe unpacks itself into
a temp directory on every single launch, and Qt is large — and you can replace
a file in it without rebuilding. The single exe is easier to carry; the folder
is easier to live with.

Other flags: `-Clean` wipes `build/` and `dist/` first, `-SkipTests` skips the
test run (don't, for something going to a counter).

**Why there is no prebuilt exe in this repo:** PyInstaller does not
cross-compile. A Windows binary can only be produced on Windows.

---

## What to take with you

| One-file build | Folder build |
|---|---|
| `dist\BetterSearch.exe` | the whole `dist\BetterSearch\` folder |
| **and** `bettersearch.toml` in the same folder | (config is already copied in) |

`bettersearch.toml` is deliberately **not** bundled inside the exe. It stays
beside it as an editable file so ranking weights, timeouts and endpoints can be
retuned on the spot without a rebuild — which is exactly the sort of thing a
field test turns up. The build script copies it next to the exe for you.

The target machine needs no Python installed.

---

## First launch, on a machine that has never run it

1. Windows SmartScreen will probably say *"Windows protected your PC"*. The exe
   is unsigned, which is normal for an internally built tool and not a sign
   anything is wrong. **More info → Run anyway.** If the machine is locked down
   by IT policy this may be blocked outright — worth knowing before you are
   standing at the counter with a customer.
2. The window opens on the **Accounts** setup panel. Enter both logins. They go
   to Windows Credential Manager on *that* machine — credentials do not travel
   with the exe, so each machine is set up once.
3. Search something you know the answer to. A part number is the best first
   test: it should come back at rank 1 with a green badge.

---

## Field-test checklist

Things worth deliberately trying, roughly in order of how likely they are to
surface something:

- **A known part number.** Rank 1, green badge, both sources if both carry it.
- **A descriptive search** — "1/3hp 1550rpm condenser fan motor". This is the
  query shape that was broken until recently; it exercises Neuco's keyword mode
  and URI's slow path.
- **A part that is out of stock at your branch.** Expand the row: the branch
  list should name stores that have it, with counts.
- **A compressor with a supersede.** Expand it and check the cross-reference
  section lists the replacement.
- **Compare.** Tick two similar line sets and open the comparison — the
  differing row should be highlighted.
- **Click a part number.** It should copy, with a toast confirming.
- **Switch branch** from the header chip, then re-check stock on the same part
  and confirm the figures changed.
- **Pull the network** mid-search. You should get a warning and whatever the
  other source returned, not a hang or a crash.

### If something looks wrong

Options → Logs → **Open log folder**, or go straight to:

```
%APPDATA%\BetterSearch\
```

`bettersearch.log` records every search, how long it took, how many results
each source returned and any provider error. It contains no passwords, no
session cookies and no card data. That file plus a description of what you
searched is enough to diagnose almost anything.

The same folder holds `results.sqlite3` (the accumulating local index),
`branches.json`, `appearance.json` and the per-provider cookie jars. Deleting
any of them is safe; the app rebuilds them.

### Known rough edges

- **URI is slow on broad descriptive queries** — up to ~20s, which is the
  configured timeout. Narrower queries are much faster. If timeouts are common
  in practice, raise `request_timeout` under `[providers.uri]` in
  `bettersearch.toml`.
- **Over-fetch is unproven in the field.** The log line to look for is
  `over-fetch via search page size honoured (N tiles, 1 request)`. If it says
  the search endpoint ignored page size and fell through, URI's paging wants
  something we have not worked out yet.
- **Nearby-branch stock** is parsed from a column grid whose alignment is
  positional. If quantities look wrong, they will look *obviously* wrong
  (attached to the wrong store) rather than subtly — the parser refuses to
  guess when the columns do not line up, so the more likely failure is no
  quantities at all.
