# Local privacy words and generic names

Copy `privacy-words.local.example` to `.privacy-words.local` at the repository root.
The local file is ignored by Git. Its format is UTF-8 text, one literal term per
line, case-insensitive. Empty lines are ignored. There are no comments, regexes
or configuration keys. Populate it privately; never commit the terms. The
example contains neutral placeholders only.

The comms guard and open-source configuration check share the same checker.
Without the local file they report one line and still check home paths and
non-example email addresses. Matches are reported without their text.

## Migration

- New KB audit installs use `org.eos.kb-audit`. Reinstalling on a machine with
  the previous audit plist preserves that file and its label, avoiding a second
  scheduled job. No manual rename is required.
- New work KB installs create `bin/eos-kb-capture.sh`. Existing capture links
  remain usable and are left in place, pointing to the same script.
- Migration defaults to `high-value` for work. The previous scope spelling is
  still accepted, including when using an existing custom scope file.
- Configure the owner's agent-profile path in the active profile's local
  context. Shared rules no longer assume an owner-specific filename.
- The core rules SHA changed. Re-paste saved chat instructions after reviewing
  local rule edits against the files listed in the PR.

Investigation policy changes are on hold. No private investigation config keys
are introduced by this change.
