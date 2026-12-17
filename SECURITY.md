# Security Policy

## Supported versions

Security fixes are made on the `master` branch and released in the next version
on PyPI. Only the latest release gets fixes; please upgrade before reporting.

| Version          | Supported |
| ---------------- | --------- |
| Latest release   | Yes       |
| Older releases   | No        |

## Reporting a vulnerability

Please do **not** open a public GitHub issue, pull request or discussion for a
security problem.

Report it privately, by either:

- GitHub private vulnerability reporting: the **Security** tab of this
  repository, then **Report a vulnerability**; or
- email to Jasem Mutlaq at mutlaqja@ikarustech.com, with `[SECURITY] indiwebmanager`
  in the subject.

Please include:

- the version or commit you tested;
- the affected endpoint, file or function;
- steps to reproduce, ideally a minimal proof of concept;
- the impact as you understand it;
- how you would like to be credited, if at all.

Test only against installations you own. Do not test against other people's
observatories or devices.

## What to expect

- We aim to acknowledge a report within 7 days.
- We aim to confirm or reject it, and share a fix plan, within 30 days.
- When a fix is released, we credit the reporter in the release notes unless
  they ask us not to. We may publish a GitHub security advisory, and request a
  CVE for serious issues.

This is a volunteer-maintained project, so these are goals rather than
guarantees. Please allow up to 90 days from the report before disclosing
publicly, or tell us if you need a different timeline.

## Deployment and trust model

INDI Web Manager has **no login, by design**: clients such as KStars use its API
directly. Anyone who can reach its port
(8624 by default) can start and stop the INDI server and drivers, change
profiles, and reboot or power off the machine, if it was started with those
rights. It is meant for a trusted local network, such as an observatory or home
network.

- Do not expose the web manager directly to the internet. Use a VPN or an SSH
  tunnel for remote access.
- Run it as an ordinary user, not as root.
- Use `--host 127.0.0.1` if only local clients, such as KStars on the same
  machine, need it.
- Driver scripts in a profile, and custom drivers, run programs on the host by
  design. Anyone who can change profiles can therefore run programs that are
  already installed on the host.

Reports that only restate the lack of a login on a trusted network are
not treated as vulnerabilities. Reports that show code execution, file access
or similar beyond what the API is meant to allow are, as are ways to reach the
API from outside that trusted network, for example from a web page in the
user's browser.
