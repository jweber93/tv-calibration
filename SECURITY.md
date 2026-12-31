# Security

## Report a Problem

Please don't open a public issue. [Report it privately](https://github.com/jweber93/tv-calibration/security/advisories/new) with the steps to reproduce it and what an attacker could do.

Fixes go to `main` and the `latest` Docker image. Older versions are not patched.

## What to Expect From the App

The server and the Windows companion tools have no login. They are meant for a network you trust, and should not be reachable from the internet. Lack of a login is a known limit, not a vulnerability.

Please do report anything that goes beyond that, such as running commands, reading files outside the watch folder, leaking an API key, or a website being able to control the app through your browser.
