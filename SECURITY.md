# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem. Report it privately through GitHub's private
vulnerability reporting: on the repository page, open the **Security** tab and choose **Report a vulnerability**.

Please include what you found, the steps to reproduce it, and the version (`news-digest --version`). Never send
real API keys or personal data in a report.

You will get an answer as soon as possible. This is a personal project with one maintainer, so please allow some
days. When a fix is ready, it is released and the report is credited, unless you ask otherwise.

## Supported versions

Only the latest release gets security fixes.

## Scope

News Digest is a single-user app that runs on your own machine. These parts matter most:

- The web app listens on 127.0.0.1 only. Every request must have an allowed `Host`, and every write needs the page
  token and a matching `Origin`. With `remote_access = "tailscale"`, the main port also needs an allowed Tailscale
  login.
- Feed and article text is untrusted. The model has no tools and gets no file paths, settings or keys. Output can
  only link to items the app fetched.
- Keys live in key files (mode 600) or environment variables, never in the config file. They must never show up
  in logs, run files, events or pages.
- The app fetches article pages, so it must refuse loopback, private and link-local addresses (also after a
  redirect).

Out of scope: problems that need an attacker who can already run code as your user or read your files, and
Tailscale Funnel (the app does not support it).
