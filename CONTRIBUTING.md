# Contributing

Thanks for wanting to help. Bug reports, hardware findings, fixes, ports and
improvements to the guide are all welcome.

## Before you start

- **Found a bug?** Open an issue with the bug report form. Attach the lines from
  Live's `Log.txt` that mention `MVave` or `SMC`: they usually say what went
  wrong. [docs/INSTALL.md](docs/INSTALL.md) says where `Log.txt` lives.
- **Measured something on the hardware?** Use the hardware finding form. The
  reference in [docs/HARDWARE.md](docs/HARDWARE.md) is built from measurements,
  so say how you measured (the probe in [docs/PROBE.md](docs/PROBE.md), a MIDI
  monitor, …) and on which firmware or editor version.
- **Planning a larger change?** Open an issue first, so we can agree on the
  approach before you spend the time.

## Working on the scripts

Read [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) first: it explains how Live
loads the scripts, how the three of them share work, and the `_Framework`
pitfalls that fail silently.

1. Run the self-test. It runs all three scripts against a fake Live in under a
   second, with no DAW or controller needed:

   ```sh
   python3 tools/stepseq_selftest.py
   ```

2. Add a check to the self-test for what you changed, where the fakes allow it.
3. Try it in Live with the controller if you can (copy the three script folders
   into Live's MIDI Remote Scripts folder and restart Live). Say in the pull
   request which Live version and OS you tried, or that you could not.
4. Bump `SCRIPT_REVISION` in the script you changed, so it is clear which
   version someone has installed.

Keep to the habits the code already has: `getattr`-guarded calls into Live's API,
log lines that print once, and comments that say *why*.

## Licensing of contributions

This repository mixes licences (see [LICENSE.md](LICENSE.md)):

- Files with an `SPDX-License-Identifier: AGPL-3.0-or-later` line: your
  contribution is licensed under the AGPL 3.0 or later.
- The user guide and photo (CC BY-SA 4.0): your contribution is licensed under
  CC BY-SA 4.0.
- SDR3078's original files, which have no licence yet: by contributing, you
  license *your own changes* to them under the AGPL 3.0 or later. The files as a
  whole stay unlicensed until SDR3078 chooses a licence.
- New files: add the two SPDX header lines, as the fork's own files do.

Only submit work you wrote yourself or have the right to submit.

## Conduct

Everyone taking part is expected to follow the
[Code of Conduct](CODE_OF_CONDUCT.md).
